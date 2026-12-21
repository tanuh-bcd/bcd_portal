"""Preview / send / list Data QC low-score alert emails.

Safe by default: every mode except --send only reads and prints; nothing is emailed.

    # What would qualify? (reads only; never sends)
    PYTHONPATH=. python -m backend.src.jobs.send_data_qc_alerts --pending

    # Preview one alert exactly as it would be sent (reads only; never sends)
    PYTHONPATH=. python -m backend.src.jobs.send_data_qc_alerts --session-id <ID>

    # Actually send one (requires DATA_QC_ALERT_ENABLED=true; honours DATA_QC_ALERT_TEST_RECIPIENT)
    PYTHONPATH=. python -m backend.src.jobs.send_data_qc_alerts --session-id <ID> --send [--force]

    # Re-send alerts whose delivery failed
    PYTHONPATH=. python -m backend.src.jobs.send_data_qc_alerts --retry-failed
"""
import argparse
import re

from sqlalchemy import text

from ..core import email as email_service
from ..core.config import settings
from ..db.session import get_db, get_questionnaire_db
from ..models.models import EmailTemplate
from ..services import data_qc_alerts as alerts


def _plain(html: str) -> str:
    t = re.sub(r"<(br|/p|/li|/tr|/ul)\s*/?>", "\n", html)
    t = re.sub(r"<li[^>]*>", "  - ", t)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"<[^>]+>", "", t)).strip()


def preview(q_db, app_db, session_id: str) -> None:
    plan = alerts.build_plan(q_db, app_db, session_id)
    if plan is None:
        print(f"No Data QC row for session {session_id}.")
        return
    print(f"Session {session_id}: Data QC {plan.score}% (threshold: below {settings.DATA_QC_ALERT_THRESHOLD}%)")
    if plan.score >= settings.DATA_QC_ALERT_THRESHOLD:
        print("-> Not below the threshold: an alert would NOT be sent.")
    if alerts.before_start_date(plan):
        print(f"-> Submitted before {settings.DATA_QC_ALERT_START_DATE}: an alert would NOT be sent (needs --force).")
    if plan.skip_reason:
        print(f"-> Would be SKIPPED: {plan.skip_reason}")
        return
    template = app_db.query(EmailTemplate).filter(EmailTemplate.template_key == alerts.TEMPLATE_KEY).first()
    if not template:
        print(f"-> Email template '{alerts.TEMPLATE_KEY}' is not in the database yet "
              f"(run database/migrations/20261221_add_data_qc_alert_template.sql).")
        return
    variables = dict(plan.variables)
    variables.setdefault("login_url", email_service.resolve_portal_login_url(variables.get("hospital_name")))
    print(f"To:      {plan.to_email}" + ("   [TEST MODE redirect]" if plan.test_mode else ""))
    print(f"Cc:      {', '.join(plan.cc) if plan.cc else '-'}")
    print(f"Subject: {email_service._render(template.subject, variables)}")
    print("-" * 70)
    print(_plain(email_service._render(template.body_html, variables)))
    print("-" * 70)
    print("PREVIEW ONLY - nothing was sent. Alerts enabled:", settings.DATA_QC_ALERT_ENABLED)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--session-id")
    ap.add_argument("--send", action="store_true", help="actually send (needs DATA_QC_ALERT_ENABLED=true)")
    ap.add_argument("--force", action="store_true", help="send even if already sent or not below the threshold")
    ap.add_argument("--pending", action="store_true", help="list low-score sessions with no alert logged (never sends)")
    ap.add_argument("--retry-failed", action="store_true", help="re-send alerts whose delivery failed")
    args = ap.parse_args()

    q_db, app_db = next(get_questionnaire_db()), next(get_db())

    if args.pending:
        rows = alerts.pending_sessions(q_db)
        print(f"{len(rows)} session(s) below {settings.DATA_QC_ALERT_THRESHOLD}% with no alert logged, submitted since {settings.DATA_QC_ALERT_START_DATE} (nothing sent):")
        for sid, score, version in rows[:50]:
            print(f"  {sid}  v{version}  {score}%")
        if len(rows) > 50:
            print(f"  ... and {len(rows) - 50} more")
        return

    if args.retry_failed:
        if not settings.DATA_QC_ALERT_ENABLED:
            raise SystemExit("Data QC alerts are disabled. Set DATA_QC_ALERT_ENABLED=true after approval.")
        failed = [r[0] for r in q_db.execute(text("SELECT session_id FROM session_qc_alert_log WHERE status = 'failed'")).fetchall()]
        print(f"Retrying {len(failed)} failed alert(s)")
        for sid in failed:
            print(f"  {sid}: {alerts.send_alert_for_session(q_db, app_db, sid, force=True)}")
        return

    if not args.session_id:
        ap.error("give --session-id, --pending or --retry-failed")

    if args.send:
        if not settings.DATA_QC_ALERT_ENABLED:
            raise SystemExit("Data QC alerts are disabled. Set DATA_QC_ALERT_ENABLED=true after approval.")
        print(f"{args.session_id}: {alerts.send_alert_for_session(q_db, app_db, args.session_id, force=args.force)}")
    else:
        preview(q_db, app_db, args.session_id)


if __name__ == "__main__":
    main()
