"""Run Assessment QC for one subject and store the result (upsert)."""
import datetime
import json
import logging
from contextlib import contextmanager
from typing import Optional

from sqlalchemy import text

from ..core import assessment_qc as aqc
from ..core.data_qc import QCResult
from ..models.models import AssessmentQC, DoctorAssessment
from . import assessment_qc_files

log = logging.getLogger(__name__)


@contextmanager
def open_sessions():
    """Own DB sessions for background work (the request's sessions are closed by then).
    Tests replace this with their SQLite sessions."""
    from ..db.session import SessionLocal, QuestionnaireSessionLocal
    app_db, q_db = SessionLocal(), QuestionnaireSessionLocal()
    try:
        yield app_db, q_db
    finally:
        app_db.close()
        q_db.close()


def _breast_inputs(assessment: DoctorAssessment):
    findings = assessment.clinical_findings
    if isinstance(findings, str):
        try:
            findings = json.loads(findings)
        except ValueError:
            findings = None
    findings = findings or {}
    right, left = dict(findings.get("right") or {}), dict(findings.get("left") or {})
    # The form also stores BIRADS/density in flat columns (right = mammo_*, left = us_biopsy_*).
    for side, col_b, col_d in ((right, assessment.mammo_birads, assessment.mammo_density),
                               (left, assessment.us_biopsy_birads, assessment.us_biopsy_density)):
        side["birads"] = side.get("birads") or col_b
        side["density"] = side.get("density") or col_d
    return right, left


def build_input(app_db, q_db, assessment: DoctorAssessment, inspect_files: bool) -> aqc.AssessmentInput:
    right, left = _breast_inputs(assessment)
    attachments = {}
    for att in sorted(assessment.attachments, key=lambda a: a.id or 0):
        attachments[att.file_type] = (att.storage_url, att.file_name)   # latest row wins
    category = None
    try:
        row = q_db.execute(text("SELECT risk_category FROM session_table WHERE session_id = :sid"),
                           {"sid": assessment.patient_session_id}).fetchone()
        category = row[0] if row else None
    except Exception:
        pass
    inp = aqc.AssessmentInput(
        right=right, left=left,
        doctor_risk_class=assessment.doctor_risk_class,
        snehitha_category=category,
        attachments={k: v[1] for k, v in attachments.items()},
    )
    if inspect_files:
        inp.file_facts, inp.report = assessment_qc_files.collect(attachments)
    return inp


def run_assessment_qc(app_db, q_db, patient_session_id: str, inspect_files: bool = True) -> Optional[QCResult]:
    assessment = (app_db.query(DoctorAssessment)
                  .filter(DoctorAssessment.patient_session_id == patient_session_id).first())
    if assessment is None:
        return None
    result = aqc.evaluate_assessment(build_input(app_db, q_db, assessment, inspect_files))
    row = app_db.get(AssessmentQC, patient_session_id)
    if row is None:
        row = AssessmentQC(patient_session_id=patient_session_id)
        app_db.add(row)
    row.assessment_id = assessment.id
    row.qc_score = result.score
    row.qc_status = result.status
    row.passed_checks = result.passed_checks
    row.total_checks = result.total_checks
    row.checks_json = json.dumps(aqc.checks_payload(result))
    row.updated_at = datetime.datetime.utcnow()
    app_db.commit()
    return result


def run_in_background(patient_session_id: str) -> None:
    """Background-task entry point. QC must never affect an assessment save, so errors are swallowed."""
    try:
        with open_sessions() as (app_db, q_db):
            run_assessment_qc(app_db, q_db, patient_session_id)
    except Exception:
        log.exception("assessment QC failed for %s", patient_session_id)
