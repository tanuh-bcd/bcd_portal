import json
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import text, bindparam
from ..db.session import get_db, get_questionnaire_db, get_pilot_deployment_db
from ..models.models import DoctorAssessment, Attachment, Hospital, AssessmentQC
from ..schemas.schemas import PatientSessionListItem, PatientSessionDetail, DataQCDetail
from ..core import assessment_qc
from ..core.pilot_study import is_pilot_study_hospital
from ..mammogram_service import get_pilot_deployment_submission_counts
from .auth import get_current_user
from typing import Dict, List

router = APIRouter()

_qpath = Path(__file__).resolve().parent / "questionnaire_en.json"
_Q_TEXT_MAP: Dict[str, str] = {}
if _qpath.exists():
    with open(_qpath, encoding="utf-8") as _f:
        _Q_TEXT_MAP = {k: v.get("question", k) for k, v in json.load(_f).get("questions", {}).items()}

INSTITUTE_QUESTIONS = (
    "Institute Name",
    "Institute Name:",
    "Enter the Hospital ID(If any, else leave):",
    "Enter the Institution Name (if any, else leave)",
    "Enter the Institution Name (If any, else leave)",
    "Q45",
)

PATIENT_ID_QUESTIONS = (
    "Enter your Patient ID(if any, else leave):",
    "Enter your subject ID:",
    "Enter Subject ID (if any, else leave)",
    "Q44",
)

INSTITUTE_QUESTION_KEYS = ("V2_Q02",)
PATIENT_ID_QUESTION_KEYS = ("V2_Q01",)


def _get_hospital_name(app_db, hospital_id):
    hospital = app_db.query(Hospital).filter(Hospital.id == hospital_id).first()
    return hospital.name if hospital else None


TEST_HOSPITAL_VIEWERS = ('manisha.verma@tanuh.ai',)


def _excluded_hospitals(current_user):
    if current_user.get("email", "").lower() in TEST_HOSPITAL_VIEWERS:
        return ('Tanuh Foundation', 'Pilot Study -Test')
    return ('Test', 'Tanuh Foundation', 'Pilot Study -Test')


QC_VIEWER_HOSPITALS = ('Test', 'Tanuh Foundation')


def _can_view_data_qc(app_db, current_user) -> bool:
    """Data QC is visible only to logins of the Test / Tanuh Foundation hospitals."""
    hospital_id = current_user.get("hospital_id")
    if not hospital_id:
        return False
    return _get_hospital_name(app_db, hospital_id) in QC_VIEWER_HOSPITALS


def _get_data_qc_summaries(q_db, session_ids) -> dict:
    if not session_ids:
        return {}
    try:
        rows = q_db.execute(
            text("SELECT session_id, qc_score, qc_status FROM session_qc_table WHERE session_id IN :ids")
            .bindparams(bindparam("ids", expanding=True)),
            {"ids": list(session_ids)},
        ).fetchall()
    except Exception:
        return {}
    return {r[0]: {"data_qc_score": r[1], "data_qc_status": r[2]} for r in rows}


def _get_assessment_qc_summaries(app_db, session_ids) -> dict:
    if not session_ids:
        return {}
    try:
        rows = app_db.query(AssessmentQC).filter(AssessmentQC.patient_session_id.in_(list(session_ids))).all()
    except Exception:
        return {}
    return {r.patient_session_id: {"assessment_qc_score": r.qc_score, "assessment_qc_status": r.qc_status} for r in rows}


def _get_attachment_flags(assessment):
    att_types = set()
    if assessment:
        for att in assessment.attachments:
            att_types.add(att.file_type)

    all_4_mammo = all(t in att_types for t in ('mammo_cc_left', 'mammo_cc_right', 'mammo_mlo_left', 'mammo_mlo_right'))
    has_mammo_reading = 'mammo_reading' in att_types
    has_us_video = 'us_video' in att_types
    has_us_reading = 'us_reading' in att_types

    smr = all_4_mammo and has_us_reading and not has_mammo_reading and not has_us_video

    return {
        "has_assessment": assessment is not None,
        "has_mammo_dicom": all_4_mammo,
        "has_mammo_reading": "SMR" if smr else ("Yes" if has_mammo_reading else ""),
        "has_us_video": "SMR" if smr else ("Yes" if has_us_video else ""),
        "has_us_reading": "SMR" if smr else ("Yes" if has_us_reading else ""),
        "has_biopsy": 'biopsy_reading' in att_types,
        "has_additional_docs": any(t.startswith('additional_') for t in att_types),
    }


_PILOT_RISK_CATEGORY_LABELS = {
    "LOW_RISK": "Low Risk",
    "HIGH_RISK": "High Risk",
}


def _get_pilot_deployment_sessions(pilot_db: Session, institute_names: list) -> list:
    """Subjects submitted for a pilot-study institute in the separate
    pilot_deployment schema (subjects/patient_details/pilot_result) -- that
    app has no clinical assessment/DICOM/report workflow of its own, so these
    rows always come back with every has_* flag false. Only sessions with a
    completed pilot_result count as submitted; an incomplete/abandoned
    session with no result yet is excluded, matching
    get_pilot_deployment_submission_counts."""
    names = [n for n in institute_names if is_pilot_study_hospital(n)]
    if not names:
        return []
    try:
        rows = pilot_db.execute(text("""
            SELECT pd.session_id, pd.institute, pd.subject_id, pd.created_at,
                   pr.risk_class, pr.risk_score
            FROM patient_details pd
            JOIN pilot_result pr ON pr.session_id = pd.session_id
            WHERE pd.institute IN :names
        """), {"names": tuple(names)}).fetchall()
    except Exception:
        return []

    result = []
    for row in rows:
        session_id, institute, subject_id, created_at, risk_class, risk_score = row
        result.append({
            "id": session_id,
            "patient_id": subject_id or "",
            "hospital_name": institute,
            "consent_scanned_url": None,
            "consent_timestamp": created_at,
            "snehita_risk": str(risk_score) if risk_score is not None else None,
            "risk_category": _PILOT_RISK_CATEGORY_LABELS.get(risk_class, risk_class or ""),
            "data_source": "pilot_deployment",
            "has_assessment": False,
            "has_mammo_dicom": False,
            "has_mammo_reading": "",
            "has_us_video": "",
            "has_us_reading": "",
            "has_biopsy": False,
            "has_additional_docs": False,
        })
    return result


def _get_pilot_deployment_session_detail(pilot_db: Session, session_id: str):
    """Full detail (patient details + questionnaire answers + result) for a
    pilot_deployment session, or None if it isn't one."""
    try:
        pd_row = pilot_db.execute(text("""
            SELECT pd.session_id, pd.institute, pd.subject_id, pd.created_at,
                   pd.age, pd.height_cm, pd.weight_kg, pd.tobacco_use, pd.alcohol_use,
                   pr.risk_class, pr.risk_score
            FROM patient_details pd
            LEFT JOIN pilot_result pr ON pr.session_id = pd.session_id
            WHERE pd.session_id = :sid
        """), {"sid": session_id}).fetchone()
        if not pd_row:
            return None
        q_rows = pilot_db.execute(text("""
            SELECT id, question_text, answer, created_at FROM pilot_questionnaire
            WHERE session_id = :sid ORDER BY question_number ASC, id ASC
        """), {"sid": session_id}).fetchall()
    except Exception:
        return None

    (sid, institute, subject_id, created_at, age, height, weight,
     tobacco, alcohol, risk_class, risk_score) = pd_row
    responses = []
    n = 0
    for label, val in (("Age", age), ("Height (cm)", height), ("Weight (kg)", weight),
                       ("Tobacco use", tobacco), ("Alcohol use", alcohol)):
        n += 1
        responses.append({"id": n, "question": label,
                          "answer": "" if val is None else str(val), "created_at": created_at})
    for r in q_rows:
        n += 1
        responses.append({"id": n, "question": r[1] or "", "answer": r[2] or "",
                          "created_at": r[3] or created_at})

    return {
        "id": sid,
        "patient_id": subject_id or "",
        "hospital_name": institute,
        "consent_scanned_url": None,
        "consent_timestamp": created_at,
        "snehita_risk": str(risk_score) if risk_score is not None else None,
        "risk_category": _PILOT_RISK_CATEGORY_LABELS.get(risk_class, risk_class or ""),
        "responses": responses,
        "assessment": None,
        **_get_attachment_flags(None),
    }


@router.get("/hospital-summary")
def get_hospital_summary(
    q_db: Session = Depends(get_questionnaire_db),
    app_db: Session = Depends(get_db),
    pilot_db: Session = Depends(get_pilot_deployment_db),
    current_user: dict = Depends(get_current_user)
):
    is_super_viewer = current_user.get("is_super_viewer", False) or \
        current_user.get("email", "").lower().endswith("@tanuh.ai")
    if not is_super_viewer:
        raise HTTPException(status_code=403, detail="Not authorized")

    hospitals = app_db.query(Hospital).filter(
        ~Hospital.name.in_(_excluded_hospitals(current_user))
    ).order_by(Hospital.name).all()
    # Pilot study hospitals are hidden from the portal for now.
    hospitals = [h for h in hospitals if not is_pilot_study_hospital(h.name)]
    if not hospitals:
        return []

    valid_names = [h.name for h in hospitals]
    params = {
        "inst_questions": INSTITUTE_QUESTIONS,
        "inst_question_keys": INSTITUTE_QUESTION_KEYS,
        "valid_names": tuple(valid_names),
    }

    session_hosp_rows = q_db.execute(text("""
        SELECT s.session_id, sd_inst.answer AS hospital_name
        FROM session_table s
        JOIN (
            SELECT session_id, MIN(answer) AS answer
            FROM session_data_table
            WHERE (question_key IN :inst_question_keys OR question IN :inst_questions)
              AND answer IN :valid_names
            GROUP BY session_id
        ) sd_inst ON s.session_id = sd_inst.session_id
        WHERE s.snehita_lifetime_risk IS NOT NULL
    """), params).fetchall()

    subject_counts = {}
    hospital_by_session = {}
    for row in session_hosp_rows:
        sid, hname = row[0], row[1]
        subject_counts[hname] = subject_counts.get(hname, 0) + 1
        hospital_by_session[sid] = hname

    assessment_counts = {}
    all_ids = list(hospital_by_session.keys())
    if all_ids:
        assessed_rows = app_db.query(DoctorAssessment.patient_session_id).filter(
            DoctorAssessment.patient_session_id.in_(all_ids)
        ).all()
        for r in assessed_rows:
            hname = hospital_by_session.get(r[0])
            if hname:
                assessment_counts[hname] = assessment_counts.get(hname, 0) + 1

    # The pilot_deployment app has no clinical-assessment phase. Its completed
    # submissions count as subjects only; assessment_count reflects only
    # assessments actually submitted (DoctorAssessment rows).
    pilot_submission_counts = get_pilot_deployment_submission_counts(pilot_db)

    result = []
    for h in hospitals:
        pilot_count = pilot_submission_counts.get(h.name, 0) if is_pilot_study_hospital(h.name) else 0
        result.append({
            "hospital_name": h.name,
            "short_name": h.short_name,
            "state": h.state,
            "subject_count": subject_counts.get(h.name, 0) + pilot_count,
            "assessment_count": assessment_counts.get(h.name, 0),
        })

    return result


SORT_COLUMN_MAP = {
    "date": "s.session_start_time",
    "risk": "FIELD(s.risk_category, 'Baseline Risk', 'Evident Risk', 'Significant Risk', 'High Risk')",
    "assessment": None,
}


def _build_order_clause(sort_param):
    if not sort_param:
        return "s.session_start_time DESC"

    clauses = []
    for part in sort_param.split(","):
        part = part.strip()
        if ":" in part:
            key, direction = part.split(":", 1)
        else:
            key, direction = part, "asc"

        key = key.strip().lower()
        direction = direction.strip().upper()
        if direction not in ("ASC", "DESC"):
            direction = "ASC"

        col = SORT_COLUMN_MAP.get(key)
        if col:
            clauses.append(f"{col} {direction}")

    return ", ".join(clauses) if clauses else "s.session_start_time DESC"


@router.get("/sessions", response_model=List[PatientSessionListItem])
def get_patient_sessions(
    sort: str = None,
    hospital_name: str = None,
    q_db: Session = Depends(get_questionnaire_db),
    app_db: Session = Depends(get_db),
    pilot_db: Session = Depends(get_pilot_deployment_db),
    current_user: dict = Depends(get_current_user)
):
    is_super_viewer = current_user.get("is_super_viewer", False) or \
        current_user.get("email", "").lower().endswith("@tanuh.ai")
    order_clause = _build_order_clause(sort)
    pilot_institute_names = []

    if is_super_viewer:
        if hospital_name:
            valid_names = [] if is_pilot_study_hospital(hospital_name) else [hospital_name]
        else:
            valid_names = [
                h.name for h in
                app_db.query(Hospital.name).filter(
                    ~Hospital.name.in_(_excluded_hospitals(current_user))
                ).all()
                if not is_pilot_study_hospital(h.name)  # pilot hospitals hidden
            ]
        if not valid_names:
            return []
        pilot_institute_names = valid_names

        rows = q_db.execute(text(f"""
            SELECT s.session_id, s.session_start_time, s.snehita_lifetime_risk,
                   pid.answer AS patient_id, s.risk_category,
                   hosp.answer AS hospital_name, s.consent_url
            FROM session_table s
            JOIN (
                SELECT session_id, MIN(answer) AS answer
                FROM session_data_table
                WHERE (question_key IN :institute_question_keys OR question IN :institute_questions)
                  AND answer IN :valid_names
                GROUP BY session_id
            ) hosp ON s.session_id = hosp.session_id
            LEFT JOIN (
                SELECT session_id, MIN(answer) AS answer
                FROM session_data_table
                WHERE (question_key IN :patient_id_question_keys OR question IN :patient_id_questions)
                GROUP BY session_id
            ) pid ON s.session_id = pid.session_id
            WHERE s.snehita_lifetime_risk IS NOT NULL
            ORDER BY {order_clause}
        """), {
            "valid_names": tuple(valid_names),
            "institute_questions": INSTITUTE_QUESTIONS,
            "institute_question_keys": INSTITUTE_QUESTION_KEYS,
            "patient_id_questions": PATIENT_ID_QUESTIONS,
            "patient_id_question_keys": PATIENT_ID_QUESTION_KEYS,
        }).fetchall()
    else:
        hospital_id = current_user.get("hospital_id")
        if not hospital_id:
            raise HTTPException(status_code=400, detail="User hospital ID not found")

        hospital_name = _get_hospital_name(app_db, hospital_id)
        if not hospital_name:
            raise HTTPException(status_code=400, detail="Hospital not found")
        pilot_institute_names = [hospital_name]

        rows = q_db.execute(text(f"""
            SELECT s.session_id, s.session_start_time, s.snehita_lifetime_risk,
                   pid.answer AS patient_id, s.risk_category,
                   NULL AS hospital_name, s.consent_url
            FROM session_table s
            JOIN (
                SELECT session_id
                FROM session_data_table
                WHERE (question_key IN :institute_question_keys OR question IN :q1)
                  AND answer = :hospital_name
                GROUP BY session_id
            ) hosp ON s.session_id = hosp.session_id
            LEFT JOIN (
                SELECT session_id, MIN(answer) AS answer
                FROM session_data_table
                WHERE (question_key IN :patient_id_question_keys OR question IN :patient_id_questions)
                GROUP BY session_id
            ) pid ON s.session_id = pid.session_id
            WHERE s.snehita_lifetime_risk IS NOT NULL
            ORDER BY {order_clause}
        """), {
            "q1": INSTITUTE_QUESTIONS,
            "institute_question_keys": INSTITUTE_QUESTION_KEYS,
            "patient_id_questions": PATIENT_ID_QUESTIONS,
            "patient_id_question_keys": PATIENT_ID_QUESTION_KEYS,
            "hospital_name": hospital_name,
        }).fetchall()

    result = []
    for row in rows:
        session_id = row[0]
        assessment = app_db.query(DoctorAssessment).filter(
            DoctorAssessment.patient_session_id == session_id
        ).options(joinedload(DoctorAssessment.attachments)).first()

        flags = _get_attachment_flags(assessment)
        result.append({
            "id": session_id,
            "patient_id": row[3] or "",
            "hospital_name": row[5] or None,
            "consent_scanned_url": row[6],
            "consent_timestamp": row[1],
            "snehita_risk": row[2],
            "risk_category": row[4] or "",
            **flags,
        })

    # Pilot study sessions are hidden from the portal for now.
    # result.extend(_get_pilot_deployment_sessions(pilot_db, pilot_institute_names))

    if _can_view_data_qc(app_db, current_user):
        qc = _get_data_qc_summaries(q_db, [r["id"] for r in result])
        for r in result:
            r.update(qc.get(r["id"], {}))
        aqc_rows = _get_assessment_qc_summaries(app_db, [r["id"] for r in result])
        for r in result:
            r.update(aqc_rows.get(r["id"], {}))

    if sort and "assessment" in sort:
        for part in sort.split(","):
            part = part.strip()
            if part.startswith("assessment"):
                direction = "asc"
                if ":" in part:
                    direction = part.split(":")[1].strip().lower()
                result.sort(
                    key=lambda x: (1 if x["has_assessment"] else 0),
                    reverse=(direction == "desc")
                )
                break

    return result


@router.get("/sessions/{session_id}/qc", response_model=DataQCDetail)
def get_session_data_qc(
    session_id: str,
    q_db: Session = Depends(get_questionnaire_db),
    app_db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    if not _can_view_data_qc(app_db, current_user):
        raise HTTPException(status_code=403, detail="Not authorized")

    row = q_db.execute(text(
        "SELECT qc_score, qc_status, passed_checks, total_checks, checks_json "
        "FROM session_qc_table WHERE session_id = :sid"
    ), {"sid": session_id}).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="No Data QC result for this session")

    return {
        "score": row[0],
        "status": row[1],
        "passed_checks": row[2],
        "total_checks": row[3],
        "checks": json.loads(row[4]),
    }


@router.get("/sessions/{session_id}/assessment-qc", response_model=DataQCDetail)
def get_session_assessment_qc(
    session_id: str,
    app_db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_user)
):
    if not _can_view_data_qc(app_db, current_user):
        raise HTTPException(status_code=403, detail="Not authorized")

    row = app_db.query(AssessmentQC).filter(AssessmentQC.patient_session_id == session_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="No Assessment QC result for this session yet")

    return {
        "score": row.qc_score,
        "status": row.qc_status,
        "passed_checks": row.passed_checks,
        "total_checks": row.total_checks,
        # Labels are read from the code so wording changes apply to already-stored results.
        "checks": [{**c, "label": assessment_qc.CHECK_LABELS.get(c["key"], c["label"])}
                   for c in json.loads(row.checks_json)],
    }


@router.get("/sessions/{session_id}", response_model=PatientSessionDetail)
def get_patient_session_detail(
    session_id: str,
    q_db: Session = Depends(get_questionnaire_db),
    app_db: Session = Depends(get_db),
    pilot_db: Session = Depends(get_pilot_deployment_db),
    current_user: dict = Depends(get_current_user)
):
    hospital_id = current_user.get("hospital_id")
    if not hospital_id:
        raise HTTPException(status_code=400, detail="User hospital ID not found")

    session_row = q_db.execute(text(
        "SELECT session_id, session_start_time, snehita_lifetime_risk, risk_category, consent_url "
        "FROM session_table WHERE session_id = :sid"
    ), {"sid": session_id}).fetchone()

    patient_id_row = q_db.execute(text(
        "SELECT answer FROM session_data_table WHERE session_id = :sid "
        "AND (question_key IN :patient_id_question_keys OR question IN :patient_id_questions) LIMIT 1"
    ), {
        "sid": session_id,
        "patient_id_questions": PATIENT_ID_QUESTIONS,
        "patient_id_question_keys": PATIENT_ID_QUESTION_KEYS,
    }).fetchone()

    hospital_name_row = q_db.execute(text(
        "SELECT answer FROM session_data_table WHERE session_id = :sid AND question IN :inst_questions AND answer IS NOT NULL LIMIT 1"
    ), {"sid": session_id, "inst_questions": INSTITUTE_QUESTIONS}).fetchone()

    if not session_row:
        pilot_detail = _get_pilot_deployment_session_detail(pilot_db, session_id)
        if pilot_detail:
            is_super_viewer = current_user.get("is_super_viewer", False) or \
                current_user.get("email", "").lower().endswith("@tanuh.ai")
            if not is_super_viewer and \
                    pilot_detail["hospital_name"] != _get_hospital_name(app_db, hospital_id):
                raise HTTPException(status_code=403, detail="Not authorized")
            return pilot_detail
        raise HTTPException(status_code=404, detail="Session not found")

    response_rows = q_db.execute(text(
        "SELECT session_data_id, question, answer, created_at FROM session_data_table WHERE session_id = :sid ORDER BY created_at ASC"
    ), {"sid": session_id}).fetchall()

    responses = []
    for r in response_rows:
        raw_question = r[1] or ""
        responses.append({
            "id": abs(hash(r[0])) % 2147483647,
            "question": _Q_TEXT_MAP.get(raw_question, raw_question),
            "answer": r[2] or "",
            "created_at": r[3],
        })

    assessment = app_db.query(DoctorAssessment).filter(
        DoctorAssessment.patient_session_id == session_id
    ).options(joinedload(DoctorAssessment.attachments)).first()

    flags = _get_attachment_flags(assessment)

    return {
        "id": session_id,
        "patient_id": (patient_id_row[0] if patient_id_row else "") or "",
        "hospital_name": hospital_name_row[0] if hospital_name_row else None,
        "consent_scanned_url": session_row[4],
        "consent_timestamp": session_row[1],
        "snehita_risk": session_row[2],
        "risk_category": session_row[3] or "",
        "responses": responses,
        "assessment": assessment,
        **flags,
    }
