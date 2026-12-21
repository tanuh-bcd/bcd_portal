"""Email the hospital contact when a submission's Data QC score is below the threshold.

Safety rules (this module can email real hospital contacts):
  * OFF unless settings.DATA_QC_ALERT_ENABLED is true. Disabled => nothing is read or sent.
  * Called only from the live submit hook and the explicit CLI. The backfill never calls it,
    so scoring old sessions can never produce emails.
  * Only sessions started on/after DATA_QC_ALERT_START_DATE are alerted (no old-data emails).
  * One alert per session: session_qc_alert_log has the session_id as primary key.
  * Test/Tanuh Foundation/pilot hospitals and tanuh.ai contacts are skipped, unless
    DATA_QC_ALERT_TEST_RECIPIENT is set, which redirects EVERY alert to that reviewer.
  * Never raises: a failed email must not affect a patient's submission.
"""
import datetime
import html
import json
import logging
from dataclasses import dataclass
from typing import List, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import text

from ..core import data_qc, email as email_service
from ..core.config import settings
from ..models.models import Hospital, Question

logger = logging.getLogger(__name__)

TEMPLATE_KEY = "data_qc_low_score_alert"
MAX_REASONS_PER_CHECK = 5

SENT, FAILED, SKIPPED = "sent", "failed", "skipped"


@dataclass
class AlertPlan:
    """Everything needed to send (or preview) one alert."""
    session_id: str
    score: int
    to_email: Optional[str] = None
    variables: Optional[dict] = None
    cc: Optional[List[str]] = None
    skip_reason: Optional[str] = None      # set => do not send
    test_mode: bool = False
    started: Optional[datetime.datetime] = None   # session start (UTC), for the start-date rule


def _start_date() -> datetime.datetime:
    return datetime.datetime.strptime(settings.DATA_QC_ALERT_START_DATE.strip(), "%Y-%m-%d")


def _as_dt(value) -> Optional[datetime.datetime]:
    if isinstance(value, str):
        try:
            return datetime.datetime.fromisoformat(value)
        except ValueError:
            return None
    return value


def before_start_date(plan: "AlertPlan") -> bool:
    """True when the session predates the alert start date (or its time is unknown)."""
    return plan.started is None or plan.started < _start_date()


def _csv(value: str) -> List[str]:
    return [v.strip().lower() for v in (value or "").split(",") if v.strip()]


def _esc(value) -> str:
    return html.escape("" if value is None else str(value))


def failed_checks_html(checks: list) -> str:
    """HTML list of failed checks with their reasons (all values escaped)."""
    failed = [c for c in checks if c.get("result") == "failed"]
    if not failed:
        return "<p>No individual check details were recorded.</p>"
    items = []
    for c in failed:
        reasons = c.get("reasons") or []
        shown = "".join(f"<li>{_esc(r)}</li>" for r in reasons[:MAX_REASONS_PER_CHECK])
        more = len(reasons) - MAX_REASONS_PER_CHECK
        if more > 0:
            shown += f"<li><i>… and {more} more</i></li>"
        items.append(
            f"<li style=\"margin-bottom:10px\"><b>{_esc(c.get('label'))}</b>"
            + (f"<ul style=\"margin:4px 0 0 0;padding-left:18px\">{shown}</ul>" if shown else "")
            + "</li>"
        )
    return f"<ul style=\"padding-left:18px;margin:8px 0\">{''.join(items)}</ul>"


def _session_answers(q_db, app_db, session_id: str, version: int) -> dict:
    rows = q_db.execute(text(
        "SELECT question_key, question, answer FROM session_data_table WHERE session_id = :sid"
    ), {"sid": session_id}).fetchall()
    if version == 1:
        v1_rows = app_db.query(Question).filter(Question.version_number == 1).all()
        return data_qc.resolve_v1_answers([(r[0], r[1], r[2]) for r in rows], data_qc.build_v1_text_index(v1_rows))
    return {r[0]: r[2] for r in rows if r[0]}


def build_plan(q_db, app_db, session_id: str) -> Optional[AlertPlan]:
    """Read the stored QC result and work out who would get the alert. Sends nothing."""
    qc = q_db.execute(text(
        "SELECT c.qc_score, c.qc_status, c.passed_checks, c.total_checks, c.checks_json, "
        "       c.questionnaire_version, s.session_start_time, s.session_end_time "
        "FROM session_qc_table c JOIN session_table s ON s.session_id = c.session_id "
        "WHERE c.session_id = :sid"
    ), {"sid": session_id}).fetchone()
    if not qc:
        return None
    score, status, passed, total, checks_json, version, started, ended = qc
    checks = json.loads(checks_json)
    plan = AlertPlan(session_id=session_id, score=score, started=_as_dt(started))

    keys = data_qc.PROFILES[version]
    answers = _session_answers(q_db, app_db, session_id, version)
    subject_id = str(answers.get(keys["subject"]) or "").strip() or f"(no ID - session {session_id[:8]})"
    hospital_name = str(answers.get(keys["institute"]) or "").strip()

    hospital = None
    if hospital_name:
        hospital = next((h for h in app_db.query(Hospital).all() if h.name.strip().lower() == hospital_name.lower()), None)

    test_recipient = (settings.DATA_QC_ALERT_TEST_RECIPIENT or "").strip().lower()
    plan.test_mode = bool(test_recipient)
    if test_recipient:
        to_email, contact = test_recipient, "Reviewer"
    else:
        if hospital is None:
            plan.skip_reason = f"no registered hospital matches '{hospital_name or '(blank)'}'"
            return plan
        if hospital.name in [h.strip() for h in settings.DATA_QC_ALERT_EXCLUDED_HOSPITALS.split(",") if h.strip()]:
            plan.skip_reason = f"hospital '{hospital.name}' is excluded from alerts"
            return plan
        to_email, contact = (hospital.email or "").strip().lower(), hospital.contact_person or "Sir/Madam"
        if not to_email:
            plan.skip_reason = f"hospital '{hospital.name}' has no contact email"
            return plan
        if to_email.rsplit("@", 1)[-1] in _csv(settings.DATA_QC_ALERT_EXCLUDED_RECIPIENT_DOMAINS):
            plan.skip_reason = f"recipient domain of {to_email} is excluded"
            return plan

    shown_hospital = hospital.name if hospital else (hospital_name or "(unknown)")
    submitted = ended or started
    if isinstance(submitted, str):
        try:
            submitted = datetime.datetime.fromisoformat(submitted)
        except ValueError:
            submitted = None
    submitted_txt = ""
    if submitted:
        submitted_txt = submitted.replace(tzinfo=datetime.timezone.utc).astimezone(
            ZoneInfo(settings.REMINDER_TIMEZONE)).strftime("%d %b %Y, %H:%M")

    plan.to_email = to_email
    plan.cc = _csv(settings.DATA_QC_ALERT_CC_EMAILS)
    banner = ""
    if plan.test_mode:
        intended = hospital.email if hospital else "(no matching hospital)"
        banner = ("<p style=\"background:#fff3cd;border:1px solid #ffe08a;padding:8px 12px;border-radius:4px\">"
                  f"<b>TEST MODE</b> - this alert would normally go to {_esc(contact if hospital is None else hospital.contact_person)} "
                  f"&lt;{_esc(intended)}&gt;. It was redirected to you.</p>")
    plan.variables = {
        # plain-text values (used in the subject)
        "subject_id": subject_id, "hospital_name": shown_hospital, "qc_score": score,
        # HTML-escaped values (used in the body)
        "subject_id_html": _esc(subject_id), "hospital_name_html": _esc(shown_hospital),
        "contact_person_html": _esc(contact), "submitted_at": _esc(submitted_txt or "-"),
        "qc_status": _esc(status), "passed_checks": passed, "total_checks": total,
        "failed_count": sum(1 for c in checks if c.get("result") == "failed"),
        "threshold": settings.DATA_QC_ALERT_THRESHOLD,
        "failed_checks_html": failed_checks_html(checks),
        "test_banner": banner,
        "support_email": _esc(settings.REMINDER_SUPPORT_EMAIL or "breastcancerscreening@tanuh.ai"),
    }
    return plan


def _log(q_db, session_id: str, status: str, recipient: Optional[str], score: int, detail: str) -> None:
    q_db.execute(text("DELETE FROM session_qc_alert_log WHERE session_id = :sid"), {"sid": session_id})
    q_db.execute(text(
        "INSERT INTO session_qc_alert_log (session_id, status, recipient_email, qc_score, detail, created_at) "
        "VALUES (:sid, :st, :to, :score, :detail, :ts)"
    ), {"sid": session_id, "st": status, "to": recipient, "score": score,
        "detail": (detail or "")[:1000], "ts": datetime.datetime.utcnow()})
    q_db.commit()


def send_alert_for_session(q_db, app_db, session_id: str, force: bool = False) -> str:
    """Send the alert for one session if it qualifies. Returns a short status string.
    Never raises. Does nothing at all when alerts are disabled."""
    try:
        if not settings.DATA_QC_ALERT_ENABLED:
            return "disabled"
        plan = build_plan(q_db, app_db, session_id)
        if plan is None:
            return "no_qc_row"
        if plan.score >= settings.DATA_QC_ALERT_THRESHOLD and not force:
            return "above_threshold"
        if before_start_date(plan) and not force:
            return "before_start_date"
        existing = q_db.execute(text(
            "SELECT status FROM session_qc_alert_log WHERE session_id = :sid"), {"sid": session_id}).scalar()
        if existing in (SENT, SKIPPED) and not force:
            return f"already_{existing}"
        if plan.skip_reason:
            _log(q_db, session_id, SKIPPED, None, plan.score, plan.skip_reason)
            return f"{SKIPPED}: {plan.skip_reason}"

        ok = email_service.send_template_email(
            app_db, TEMPLATE_KEY, plan.to_email, dict(plan.variables),
            reply_to=settings.DATA_QC_ALERT_REPLY_TO or None,
            from_email=settings.DATA_QC_ALERT_FROM_EMAIL,
            cc=plan.cc,
        )
        _log(q_db, session_id, SENT if ok else FAILED, plan.to_email, plan.score,
             "" if ok else "send_template_email returned False (template missing or SMTP not configured/failed)")
        return SENT if ok else FAILED
    except Exception as e:                       # never affect the submission
        logger.error("Data QC alert failed for session %s: %s", session_id, e)
        try:
            q_db.rollback()
        except Exception:
            pass
        return f"error: {e}"


def pending_sessions(q_db) -> list:
    """Low-score sessions with no alert logged yet (informational; sends nothing).
    Works before the alert log table exists (then every low-score session is pending)."""
    try:
        return q_db.execute(text(
            "SELECT c.session_id, c.qc_score, c.questionnaire_version FROM session_qc_table c "
            "LEFT JOIN session_qc_alert_log l ON l.session_id = c.session_id "
            "JOIN session_table s ON s.session_id = c.session_id "
            "WHERE c.qc_score < :thr AND l.session_id IS NULL AND s.session_start_time >= :since "
            "ORDER BY c.qc_score ASC"
        ), {"thr": settings.DATA_QC_ALERT_THRESHOLD, "since": _start_date()}).fetchall()
    except Exception:
        q_db.rollback()
        return q_db.execute(text(
            "SELECT c.session_id, c.qc_score, c.questionnaire_version FROM session_qc_table c "
            "JOIN session_table s ON s.session_id = c.session_id "
            "WHERE c.qc_score < :thr AND s.session_start_time >= :since ORDER BY c.qc_score ASC"
        ), {"thr": settings.DATA_QC_ALERT_THRESHOLD, "since": _start_date()}).fetchall()
