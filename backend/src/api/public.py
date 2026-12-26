import math
import json
import uuid
import datetime
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File
from sqlalchemy.orm import Session
from sqlalchemy import text
from ..db.session import get_questionnaire_db, get_db
from ..core.config import settings
from ..models.models import ModelWeightsVersionControl, ModelWeights, RiskThresholdsVersionControl, RiskThresholds, Question, QuestionnaireVersion, Hospital
from ..core import data_qc
from ..services import data_qc_alerts
from google.cloud import storage
from pydantic import BaseModel
from typing import Any, Dict, Optional

router = APIRouter()


@router.get("/participant-information")
def get_participant_information(
    lang: str = "en",
    version: Optional[int] = None,
    db: Session = Depends(get_db),
):
    """Return database-managed Participant Information with English fallback."""
    row = db.execute(
        text(
            "SELECT content_json FROM participant_information_translations "
            "WHERE version_number = COALESCE(:version, (SELECT version_number FROM questionnaire_versions "
            "  WHERE is_active = 1 ORDER BY version_number DESC LIMIT 1)) "
            "AND language_code IN (:lang, 'en') AND is_active = 1 "
            "ORDER BY CASE WHEN language_code = :lang THEN 0 ELSE 1 END LIMIT 1"
        ),
        {"lang": lang, "version": version},
    ).scalar()
    if row is None:
        raise HTTPException(status_code=404, detail="Participant information not configured")
    return json.loads(row) if isinstance(row, str) else row

_questionnaire_json_path = Path(__file__).resolve().parent / "questionnaire_en.json"
_QUESTION_TEXT_MAP: Dict[str, str] = {}
if _questionnaire_json_path.exists():
    with open(_questionnaire_json_path, encoding="utf-8") as _f:
        _QUESTION_TEXT_MAP = {k: v.get("question", k) for k, v in json.load(_f).get("questions", {}).items()}


def _get_active_weights(app_db: Session) -> Dict[str, float]:
    active_version = (
        app_db.query(ModelWeightsVersionControl)
        .filter(ModelWeightsVersionControl.is_active == True)
        .first()
    )
    if not active_version:
        raise HTTPException(status_code=500, detail="No active model weights version found")

    rows = (
        app_db.query(ModelWeights)
        .filter(ModelWeights.version_number == active_version.version_number)
        .all()
    )
    return {row.feature_name: float(row.weight_value) for row in rows}


def _get_active_thresholds(app_db: Session):
    active_version = (
        app_db.query(RiskThresholdsVersionControl)
        .filter(RiskThresholdsVersionControl.is_active == True)
        .first()
    )
    if not active_version:
        raise HTTPException(status_code=500, detail="No active risk thresholds version found")

    return (
        app_db.query(RiskThresholds)
        .filter(RiskThresholds.version_number == active_version.version_number)
        .all()
    )

def _to_number(value):
    """Return value as a float if it is numeric (e.g. "27"), else None."""
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _to_int(value) -> int:
    """Best-effort int: "13", "13.5", 13 -> int; blanks / "I don't know" -> 0."""
    number = _to_number(value)
    return int(number) if number is not None and math.isfinite(number) else 0


def calculate_snehitha_risk(
    form_data: dict,
    weights: Dict[str, float],
    questionnaire_version: int = 1,
) -> str:
    if questionnaire_version == 2:
        age = _to_int(form_data.get("V2_Q03"))
        age_at_menarche = _to_int(form_data.get("V2_Q11A"))
        irregular_cycles = 1 if form_data.get("V2_Q11_CYCLES") == "No" else 0
        # V2_Q13E is now a number of months (or "I don't know"); the old
        # range label is still accepted for previously collected answers.
        breastfeeding_raw = form_data.get("V2_Q13E")
        breastfeeding_months = _to_number(breastfeeding_raw)
        breastfeeding_24m = 1 if (
            breastfeeding_raw == "Greater than 24 months"
            or (breastfeeding_months is not None and breastfeeding_months > 24)
        ) else 0
        first_degree_relatives = 1 if form_data.get("V2_Q17A") == "First Order (Mother, Sibling, Father)" else 0
        # Version 2 intentionally has no previous-biopsy question.
        previous_biopsy = 0
        is_nullipara = form_data.get("V2_Q13") == "No"
        age_first_birth = form_data.get("V2_Q13_AGE_FIRST_BIRTH")
    else:
        age = _to_int(form_data.get("Q1"))
        age_at_menarche = _to_int(form_data.get("Q10"))
        irregular_cycles = 1 if form_data.get("Q12_Current") == "No" else 0
        breastfeeding_24m = 1 if form_data.get("Q17") == "greater than 24 months" else 0
        first_degree_relatives = 1 if form_data.get("Q21") == "First Order (Mother, Sibling, Father)" else 0
        previous_biopsy = 1 if form_data.get("Q40") == "Yes" else 0
        is_nullipara = form_data.get("Q14") == "No"
        age_first_birth = form_data.get("Q16")

    # Age at first birth may be a number of years (V2 numeric input) or one
    # of the legacy range labels.
    age_first_birth_years = _to_number(age_first_birth)
    if age_first_birth_years is not None:
        age_first_birth_25_29 = 25 <= age_first_birth_years < 30
        age_first_birth_gte30 = age_first_birth_years >= 30
    else:
        age_first_birth_25_29 = age_first_birth == "25 to 29"
        age_first_birth_gte30 = age_first_birth == "After 30"

    age_first_live_birth_2529_or_nullipara = 1 if (is_nullipara or age_first_birth_25_29) else 0
    age_first_live_birth_30_or_more = 1 if age_first_birth_gte30 else 0

    logit_p = (
        weights["intercept"]
        + weights["age"] * age
        + weights["age_at_menarche"] * age_at_menarche
        + weights["irregular_cycles"] * irregular_cycles
        + weights["breastfeeding_24m"] * breastfeeding_24m
        + weights["first_degree_relatives"] * first_degree_relatives
        + weights["previous_biopsy"] * previous_biopsy
        + weights["age_first_live_birth_2529_or_nullipara"] * age_first_live_birth_2529_or_nullipara
        + weights["age_first_live_birth_30_or_more"] * age_first_live_birth_30_or_more
    )

    probability = 1 / (1 + math.exp(-logit_p))
    risk_percentage = round(probability * 100, 2)
    if math.isnan(risk_percentage):
        risk_percentage = 0.00
    return str(risk_percentage)


def determine_risk_category(risk_decimal: float, thresholds) -> str:
    for t in thresholds:
        lo = float(t.min_percentage) if t.min_percentage is not None else float("-inf")
        hi = float(t.max_percentage) if t.max_percentage is not None else float("inf")
        if lo <= risk_decimal < hi:
            return t.risk_category
    return "Unknown"


@router.post("/session/start")
def start_session(
    request: Request,
    version: Optional[int] = None,
    db: Session = Depends(get_questionnaire_db),
    app_db: Session = Depends(get_db),
):
    session_id = str(uuid.uuid4())
    ip_address = request.client.host if request.client else "unknown"
    now = datetime.datetime.utcnow()

    try:
        version_query = app_db.query(QuestionnaireVersion)
        if version is None:
            selected_version = version_query.filter(
                QuestionnaireVersion.is_active == True
            ).order_by(QuestionnaireVersion.version_number.desc()).first()
            if not selected_version:
                raise HTTPException(status_code=500, detail="No active questionnaire version configured")
        else:
            selected_version = version_query.filter(
                QuestionnaireVersion.version_number == version
            ).first()
            if not selected_version:
                raise HTTPException(status_code=404, detail="Questionnaire version not found")
        db.execute(text(
            "INSERT INTO session_table "
            "(session_id, ip_address, session_start_time, questionnaire_version) "
            "VALUES (:sid, :ip, :ts, :version)"
        ), {"sid": session_id, "ip": ip_address, "ts": now, "version": selected_version.version_number})
        db.commit()
        return {
            "success": True,
            "sessionId": session_id,
            "questionnaireVersion": selected_version.version_number,
        }
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        print(f"Error starting session: {e}")
        raise HTTPException(status_code=500, detail="Could not start session. Please try again.")


@router.post("/session/{session_id}/consent")
async def upload_public_consent(
    session_id: str,
    file: UploadFile = File(...),
    db: Session = Depends(get_questionnaire_db)
):
    session = db.execute(
        text("SELECT session_id FROM session_table WHERE session_id = :sid"),
        {"sid": session_id}
    ).fetchone()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    content = await file.read()
    extension = file.filename.rsplit('.', 1)[-1] if '.' in file.filename else 'jpg'
    upload_date = datetime.datetime.utcnow().strftime("%Y%m%d")
    blob_name = f"tanuh-data-capture/consent/{session_id}_consent_{upload_date}.{extension}"

    client = storage.Client()

    bucket = client.bucket(settings.GCP_STORAGE_BUCKET)
    blob = bucket.blob(blob_name)
    blob.upload_from_string(content, content_type=file.content_type or "application/octet-stream")
    gcs_url = f"gs://{settings.GCP_STORAGE_BUCKET}/{blob_name}"

    db.execute(
        text("UPDATE session_table SET consent_url = :url WHERE session_id = :sid"),
        {"url": gcs_url, "sid": session_id},
    )
    db.commit()

    return {"success": True, "consent_url": gcs_url}


def _record_data_qc(db, app_db, session_id, version, answers, question_rows, question_text):
    """Score the submission and store the result. Must never fail the submission."""
    if version not in data_qc.QC_VERSIONS:
        return
    try:
        answers = data_qc.normalize_live_answers(version, answers)
        keys = data_qc.PROFILES[version]
        start_time = db.execute(
            text("SELECT session_start_time FROM session_table WHERE session_id = :sid"),
            {"sid": session_id},
        ).scalar()
        if isinstance(start_time, str):
            start_time = datetime.datetime.fromisoformat(start_time)

        subject_id = str(answers.get(keys["subject"]) or "").strip()
        institute = str(answers.get(keys["institute"]) or "").strip()
        duplicate = False
        if version == 2 and subject_id and institute:
            duplicate = bool(db.execute(text(
                "SELECT COUNT(*) FROM session_data_table a "
                "JOIN session_data_table b ON a.session_id = b.session_id "
                "AND b.question_key = :ikey AND b.answer = :inst "
                "WHERE a.question_key = :skey AND a.answer = :sid AND a.session_id <> :cur"
            ), {"ikey": keys["institute"], "inst": institute, "skey": keys["subject"],
                "sid": subject_id, "cur": session_id}).scalar())

        result = data_qc.evaluate_session(
            answers=answers,
            defs=data_qc.question_defs_from_rows(question_rows),
            start_time=start_time,
            end_time=datetime.datetime.utcnow(),
            registered_hospitals={h[0] for h in app_db.query(Hospital.name).all()},
            duplicate_subject_id=duplicate,
            question_text=question_text,
            version=version,
        )
        db.execute(text(
            "INSERT INTO session_qc_table "
            "(session_id, questionnaire_version, qc_score, qc_status, passed_checks, total_checks, checks_json, created_at) "
            "VALUES (:sid, :v, :score, :status, :passed, :total, :checks, :ts)"
        ), {"sid": session_id, "v": version, "score": result.score, "status": result.status,
            "passed": result.passed_checks, "total": result.total_checks,
            "checks": json.dumps(data_qc.checks_payload(result)), "ts": datetime.datetime.utcnow()})
        db.commit()
    except Exception as e:
        db.rollback()
        print(f"Data QC failed for session {session_id}: {e}")
        return

    # Low-score alert to the hospital contact. No-op unless DATA_QC_ALERT_ENABLED=true;
    # never raises. Only this live path (and the explicit CLI) may send; the backfill never does.
    data_qc_alerts.send_alert_for_session(db, app_db, session_id)


def _has_duplicate_subject_id(db, session_id, answers):
    subject_id = str(answers.get(data_qc.SUBJECT_ID_KEY) or "").strip()
    institute = str(answers.get(data_qc.INSTITUTE_KEY) or "").strip()
    if not subject_id or not institute:
        return False

    return bool(db.execute(text(
        "SELECT 1 FROM session_data_table AS subject "
        "JOIN session_data_table AS hospital ON hospital.session_id = subject.session_id "
        "WHERE subject.question_key = :subject_key "
        "AND LOWER(TRIM(subject.answer)) = LOWER(:subject_id) "
        "AND hospital.question_key = :hospital_key "
        "AND LOWER(TRIM(hospital.answer)) = LOWER(:institute) "
        "AND subject.session_id <> :current_session_id LIMIT 1"
    ), {
        "subject_key": data_qc.SUBJECT_ID_KEY,
        "subject_id": subject_id,
        "hospital_key": data_qc.INSTITUTE_KEY,
        "institute": institute,
        "current_session_id": session_id,
    }).scalar())


class SubjectIdValidationPayload(BaseModel):
    sessionId: str
    subjectId: str
    institute: str


@router.post("/validate-subject-id")
def validate_subject_id(
    payload: SubjectIdValidationPayload,
    db: Session = Depends(get_questionnaire_db),
):
    session_row = db.execute(
        text("SELECT questionnaire_version FROM session_table WHERE session_id = :sid"),
        {"sid": payload.sessionId},
    ).fetchone()
    if not session_row:
        raise HTTPException(status_code=404, detail="Session not found. Please start a new questionnaire.")
    if int(session_row[0] or 1) != 2:
        return {"duplicate": False}

    duplicate = _has_duplicate_subject_id(db, payload.sessionId, {
        data_qc.SUBJECT_ID_KEY: payload.subjectId,
        data_qc.INSTITUTE_KEY: payload.institute,
    })
    return {"duplicate": duplicate}


class SubmitPayload(BaseModel):
    sessionId: str
    formDataEn: Dict[str, Any]


@router.post("/submit")
def submit_questionnaire(
    payload: SubmitPayload,
    db: Session = Depends(get_questionnaire_db),
    app_db: Session = Depends(get_db),
):
    session_id = payload.sessionId
    form_data_en = payload.formDataEn

    if not session_id or not form_data_en:
        raise HTTPException(status_code=400, detail="Session ID and form data are required.")

    session_row = db.execute(
        text("SELECT session_id, questionnaire_version FROM session_table WHERE session_id = :sid"),
        {"sid": session_id},
    ).fetchone()
    if not session_row:
        raise HTTPException(status_code=404, detail="Session not found. Please start a new questionnaire.")

    try:
        questionnaire_version = int(session_row[1] or 1)
        if questionnaire_version == 2 and _has_duplicate_subject_id(db, session_id, form_data_en):
            raise HTTPException(
                status_code=409,
                detail="This Subject ID is already registered for the selected hospital. "
                       "Please verify the Subject ID",
            )

        risk_percentage = None
        risk_cat = None
        weights = _get_active_weights(app_db)
        thresholds = _get_active_thresholds(app_db)
        risk_percentage = calculate_snehitha_risk(
            form_data_en, weights, questionnaire_version
        )
        risk_pct_float = float(risk_percentage)
        risk_decimal = round(risk_pct_float / 100, 4)
        risk_cat = determine_risk_category(risk_decimal, thresholds)

        question_rows = app_db.query(Question).filter(
            Question.version_number == questionnaire_version
        ).all()
        question_text_by_key = {row.question_key: row.question for row in question_rows}

        now = datetime.datetime.utcnow()
        for key, value in form_data_en.items():
            data_id = str(uuid.uuid4())
            answer = ", ".join(value) if isinstance(value, list) else str(value)
            question_text = question_text_by_key.get(key) or _QUESTION_TEXT_MAP.get(key, key)
            db.execute(
                text(
                    "INSERT INTO session_data_table "
                    "(session_data_id, session_id, question, answer, created_at, question_key, questionnaire_version) "
                    "VALUES (:did, :sid, :q, :a, :ts, :qkey, :version)"
                ),
                {"did": data_id, "sid": session_id, "q": question_text, "a": answer, "ts": now,
                 "qkey": key, "version": questionnaire_version},
            )
            now = now + datetime.timedelta(seconds=1)

        db.execute(
            text(
                "UPDATE session_table SET session_end_time = :end, snehita_lifetime_risk = :risk, risk_category = :cat WHERE session_id = :sid"
            ),
            {"end": datetime.datetime.utcnow(),
             "risk": str(risk_decimal) if risk_percentage is not None else None,
             "cat": risk_cat, "sid": session_id},
        )
        db.commit()

        _record_data_qc(db, app_db, session_id, questionnaire_version, form_data_en,
                        question_rows, question_text_by_key)

        return {
            "success": True,
            "message": "Questionnaire submitted successfully!",
            "questionnaireVersion": questionnaire_version,
            "riskCalculated": True,
            "riskPercentage": risk_percentage,
        }

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        import traceback
        print(f"Error submitting questionnaire for session {session_id}: {e!r}\n{traceback.format_exc()}")
        raise HTTPException(
            status_code=500,
            detail="Could not save your responses. Please try submitting again.",
        )
