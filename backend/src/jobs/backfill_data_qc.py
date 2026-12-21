"""Backfill Data QC for already-submitted questionnaire v1 and v2 sessions.

Idempotent: creates session_qc_table if missing, skips sessions that already
have a row (unless --rescore), and never touches session_table/session_data_table.

Usage (from repo root, env loaded):
    PYTHONPATH=. python -m backend.src.jobs.backfill_data_qc --dry-run
    PYTHONPATH=. python -m backend.src.jobs.backfill_data_qc
    PYTHONPATH=. python -m backend.src.jobs.backfill_data_qc --rescore
"""
import argparse
import collections
import datetime
import json

from sqlalchemy import text

from ..core import data_qc
from ..db.session import get_db, get_questionnaire_db
from ..models.models import Hospital, Question

CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS session_qc_table (
    session_id VARCHAR(36) NOT NULL PRIMARY KEY,
    questionnaire_version INT NOT NULL,
    qc_score INT NOT NULL,
    qc_status VARCHAR(10) NOT NULL,
    passed_checks INT NOT NULL,
    total_checks INT NOT NULL,
    checks_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_session_qc_status (qc_status)
)
"""


def run(dry_run: bool, rescore: bool, versions=None) -> None:
    q_db = next(get_questionnaire_db())
    app_db = next(get_db())
    if not dry_run:
        q_db.execute(text(CREATE_TABLE))
        q_db.commit()

    try:
        existing = {r[0] for r in q_db.execute(text("SELECT session_id FROM session_qc_table")).fetchall()}
    except Exception:
        existing = set()   # table not created yet (dry run)

    hospitals = {h[0] for h in app_db.query(Hospital.name).all()}
    summary = collections.Counter()
    fail_counts = collections.Counter()

    for version in (versions or data_qc.QC_VERSIONS):
        keys = data_qc.PROFILES[version]
        rows = app_db.query(Question).filter(Question.version_number == version).all()
        defs = data_qc.question_defs_from_rows(rows)
        qtext = {r.question_key: r.question for r in rows if r.question_key}
        text_index = data_qc.build_v1_text_index(rows) if version == 1 else {}

        sessions = q_db.execute(text(
            "SELECT session_id, session_start_time, session_end_time FROM session_table "
            "WHERE questionnaire_version = :v AND snehita_lifetime_risk IS NOT NULL "
            "ORDER BY session_start_time ASC"
        ), {"v": version}).fetchall()

        raw_by_session = collections.defaultdict(list)
        for sid, key, quest, ans in q_db.execute(text(
            "SELECT session_id, question_key, question, answer FROM session_data_table "
            "WHERE questionnaire_version = :v"
        ), {"v": version}).fetchall():
            raw_by_session[sid].append((key, quest, ans))

        # A subject ID is a duplicate only for the *later* sessions that reuse it
        # within the same hospital, so the first submission is not penalised.
        seen_ids = set()

        for sid, start, end in sessions:
            if version == 1:
                answers = data_qc.resolve_v1_answers(raw_by_session.get(sid, []), text_index)
            else:
                answers = {k: a for k, _q, a in raw_by_session.get(sid, []) if k}
            subject = str(answers.get(keys["subject"]) or "").strip().lower()
            inst = str(answers.get(keys["institute"]) or "").strip()
            dup_key = (version, inst, subject)
            duplicate = bool(subject) and dup_key in seen_ids
            if subject:
                seen_ids.add(dup_key)

            if sid in existing and not rescore:
                summary[f"v{version}_skipped_existing"] += 1
                continue

            result = data_qc.evaluate_session(
                answers=answers, defs=defs, start_time=start, end_time=end,
                registered_hospitals=hospitals, duplicate_subject_id=duplicate,
                question_text=qtext, version=version,
            )
            summary[f"v{version}_{result.status}"] += 1
            fail_counts.update(f"v{version}:{k}" for k in result.failed)
            if dry_run:
                continue

            q_db.execute(text("DELETE FROM session_qc_table WHERE session_id = :sid"), {"sid": sid})
            q_db.execute(text(
                "INSERT INTO session_qc_table "
                "(session_id, questionnaire_version, qc_score, qc_status, passed_checks, total_checks, checks_json, created_at) "
                "VALUES (:sid, :v, :score, :status, :passed, :total, :checks, :ts)"
            ), {"sid": sid, "v": version, "score": result.score, "status": result.status,
                "passed": result.passed_checks, "total": result.total_checks,
                "checks": json.dumps(data_qc.checks_payload(result)),
                "ts": datetime.datetime.utcnow()})
        if not dry_run:
            q_db.commit()

    print("DRY RUN (nothing written)" if dry_run else "Backfill written")
    print("Summary:", dict(summary))
    print("Most common failed checks:")
    for key, n in fail_counts.most_common():
        print(f"  {n:5d}  {key}  - {data_qc.CHECK_LABELS[key.split(':')[1]]}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--rescore", action="store_true", help="recompute sessions that already have a QC row")
    ap.add_argument("--versions", type=int, nargs="+", help="limit to these questionnaire versions (default: all)")
    args = ap.parse_args()
    run(args.dry_run, args.rescore, args.versions)
