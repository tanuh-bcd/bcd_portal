"""Backfill Assessment QC for assessments saved before the feature existed.

Idempotent: creates assessment_qc_table if missing, skips subjects that already
have a row (unless --rescore). Reads uploaded files from GCS (DICOM headers and
the report) unless --no-files is given.

Usage (from repo root, env loaded):
    PYTHONPATH=. python -m backend.src.jobs.backfill_assessment_qc --dry-run
    PYTHONPATH=. python -m backend.src.jobs.backfill_assessment_qc
    PYTHONPATH=. python -m backend.src.jobs.backfill_assessment_qc --rescore --no-files
"""
import argparse
import collections

from ..db.session import Base, engine, get_db, get_questionnaire_db
from ..models.models import AssessmentQC, DoctorAssessment
from ..services import assessment_qc_runner


def run(dry_run: bool, rescore: bool, inspect_files: bool) -> None:
    if not dry_run:
        AssessmentQC.__table__.create(bind=engine, checkfirst=True)
    app_db = next(get_db())
    q_db = next(get_questionnaire_db())
    try:
        existing = {r[0] for r in app_db.query(AssessmentQC.patient_session_id).all()}
    except Exception:
        existing = set()        # table not created yet (dry run)

    summary = collections.Counter()
    for (sid,) in app_db.query(DoctorAssessment.patient_session_id).all():
        if sid in existing and not rescore:
            summary["skipped (already scored)"] += 1
            continue
        if dry_run:
            summary["would score"] += 1
            continue
        try:
            result = assessment_qc_runner.run_assessment_qc(app_db, q_db, sid, inspect_files=inspect_files)
            summary[result.status if result else "no assessment"] += 1
        except Exception as exc:
            app_db.rollback()
            summary["error"] += 1
            print(f"  {sid}: {exc}")
    for k, v in sorted(summary.items()):
        print(f"{k}: {v}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--rescore", action="store_true")
    ap.add_argument("--no-files", action="store_true", help="skip reading DICOM headers / reports from GCS")
    args = ap.parse_args()
    run(args.dry_run, args.rescore, not args.no_files)
