"""Tests for the low-Data-QC alert email. Every test mocks the mail function: nothing is ever sent."""
import json
import re
from pathlib import Path

import pytest
from sqlalchemy import text

from backend.src.core import email as email_service
from backend.src.core.config import settings
from backend.src.models.models import EmailTemplate
from backend.src.services import data_qc_alerts as alerts
from backend.tests.conftest import TestQSession, TestSession

REPO = Path(__file__).resolve().parents[2]
SID = "qc-alert-1"

FAILED_CHECKS = [
    {"key": "bmi_plausible", "label": "BMI plausible", "result": "failed", "reasons": ["Height 100 cm, weight 300 kg gives BMI 300.0"]},
    {"key": "age_plausible", "label": "Age plausible", "result": "passed", "reasons": []},
]


@pytest.fixture
def sent(monkeypatch):
    """Capture instead of sending. Also guards against any real SMTP use."""
    calls = []

    def fake_send_email(to_email, subject, html, **kwargs):
        calls.append({"to": to_email, "subject": subject, "html": html, **kwargs})
        return True

    monkeypatch.setattr(email_service, "send_email", fake_send_email)
    return calls


@pytest.fixture(autouse=True)
def alert_env(monkeypatch):
    monkeypatch.setattr(settings, "DATA_QC_ALERT_ENABLED", True)
    monkeypatch.setattr(settings, "DATA_QC_ALERT_THRESHOLD", 50)
    monkeypatch.setattr(settings, "DATA_QC_ALERT_TEST_RECIPIENT", "")
    monkeypatch.setattr(settings, "DATA_QC_ALERT_CC_EMAILS", "")
    monkeypatch.setattr(settings, "DATA_QC_ALERT_START_DATE", "2026-12-21")


@pytest.fixture
def db():
    q, app = TestQSession(), TestSession()
    app.query(EmailTemplate).filter(EmailTemplate.template_key == alerts.TEMPLATE_KEY).delete()
    app.add(EmailTemplate(
        template_key=alerts.TEMPLATE_KEY,
        subject="Alert {{subject_id}} QC {{qc_score}}% {{hospital_name}}",
        body_html="{{test_banner}}<p>Dear {{contact_person_html}}</p><p>{{subject_id_html}}</p>{{failed_checks_html}}<a href=\"{{login_url}}\">x</a>",
    ))
    app.commit()
    yield q, app
    for t in ("session_qc_alert_log", "session_qc_table", "session_data_table", "session_table"):
        q.execute(text(f"DELETE FROM {t} WHERE session_id = :s"), {"s": SID})
    q.commit()
    app.query(EmailTemplate).filter(EmailTemplate.template_key == alerts.TEMPLATE_KEY).delete()
    app.commit()
    q.close(); app.close()


def seed(q, score=30, hospital="TestHospital", subject="SUBJ-001", checks=None):
    q.execute(text("INSERT OR REPLACE INTO session_table (session_id, ip_address, session_start_time, session_end_time, questionnaire_version) VALUES (:s,'1','2026-12-21 10:00:00','2026-12-21 10:09:00',2)"), {"s": SID})
    for i, (k, v) in enumerate([("V2_Q01", subject), ("V2_Q02", hospital)]):
        q.execute(text("INSERT OR REPLACE INTO session_data_table (session_data_id, session_id, question, answer, created_at, question_key, questionnaire_version) VALUES (:d,:s,'q',:a,'2026-12-21 10:00:01',:k,2)"),
                  {"d": f"{SID}-{i}", "s": SID, "a": v, "k": k})
    q.execute(text("INSERT OR REPLACE INTO session_qc_table (session_id, questionnaire_version, qc_score, qc_status, passed_checks, total_checks, checks_json) VALUES (:s,2,:sc,'Review',5,13,:c)"),
              {"s": SID, "sc": score, "c": json.dumps(checks or FAILED_CHECKS)})
    q.commit()


def log_row(q):
    return q.execute(text("SELECT status, recipient_email, detail FROM session_qc_alert_log WHERE session_id=:s"), {"s": SID}).fetchone()


class TestSafetyDefaults:
    def test_disabled_by_default_in_config(self):
        src = (REPO / "backend/src/core/config.py").read_text()
        assert '_cfg("DATA_QC_ALERT_ENABLED", "false")' in src

    def test_disabled_sends_nothing_and_logs_nothing(self, db, sent, monkeypatch):
        q, app = db
        seed(q)
        monkeypatch.setattr(settings, "DATA_QC_ALERT_ENABLED", False)
        assert alerts.send_alert_for_session(q, app, SID) == "disabled"
        assert sent == [] and log_row(q) is None

    def test_backfill_never_sends(self):
        assert "data_qc_alerts" not in (REPO / "backend/src/jobs/backfill_data_qc.py").read_text()


class TestSending:
    def test_low_score_emails_hospital_contact_with_subject_id_and_reasons(self, db, sent):
        q, app = db
        seed(q, score=30)
        assert alerts.send_alert_for_session(q, app, SID) == "sent"
        assert len(sent) == 1
        mail = sent[0]
        assert mail["to"] == "test@hospital.com"                       # TestHospital's registered contact
        assert "SUBJ-001" in mail["subject"] and "30%" in mail["subject"] and "TestHospital" in mail["subject"]
        assert "Dr. Test" in mail["html"] and "SUBJ-001" in mail["html"]
        assert "BMI plausible" in mail["html"] and "gives BMI 300.0" in mail["html"]
        assert "Age plausible" not in mail["html"]                      # passed checks are not listed
        assert log_row(q)[0] == "sent"

    def test_score_at_or_above_threshold_is_not_alerted(self, db, sent):
        q, app = db
        seed(q, score=50)
        assert alerts.send_alert_for_session(q, app, SID) == "above_threshold"
        assert sent == [] and log_row(q) is None

    def test_sessions_before_start_date_are_never_alerted(self, db, sent):
        q, app = db
        seed(q, score=20)
        q.execute(text("UPDATE session_table SET session_start_time='2026-12-20 10:00:00' WHERE session_id=:s"), {"s": SID})
        q.commit()
        assert alerts.send_alert_for_session(q, app, SID) == "before_start_date"
        assert sent == [] and log_row(q) is None
        assert SID not in [r[0] for r in alerts.pending_sessions(q)]

    def test_session_on_start_date_is_alerted(self, db, sent):
        q, app = db
        seed(q, score=20)
        assert alerts.send_alert_for_session(q, app, SID) == "sent"

    def test_no_duplicate_alert(self, db, sent):
        q, app = db
        seed(q)
        assert alerts.send_alert_for_session(q, app, SID) == "sent"
        assert alerts.send_alert_for_session(q, app, SID) == "already_sent"
        assert len(sent) == 1

    def test_failed_delivery_is_logged_and_can_be_retried(self, db, monkeypatch):
        q, app = db
        seed(q)
        monkeypatch.setattr(email_service, "send_email", lambda *a, **k: False)
        assert alerts.send_alert_for_session(q, app, SID) == "failed"
        assert log_row(q)[0] == "failed"
        ok = []
        monkeypatch.setattr(email_service, "send_email", lambda to, s, h, **k: ok.append(to) or True)
        assert alerts.send_alert_for_session(q, app, SID, force=True) == "sent"
        assert ok == ["test@hospital.com"] and log_row(q)[0] == "sent"

    def test_send_errors_never_propagate(self, db, monkeypatch):
        q, app = db
        seed(q)

        def boom(*a, **k):
            raise RuntimeError("smtp exploded")
        monkeypatch.setattr(email_service, "send_email", boom)
        result = alerts.send_alert_for_session(q, app, SID)
        assert result.startswith("error") and "smtp exploded" in result     # swallowed, reported as a status

    def test_html_in_values_is_escaped(self, db, sent):
        q, app = db
        seed(q, subject="<script>alert(1)</script>",
             checks=[{"key": "k", "label": "L<b>", "result": "failed", "reasons": ["<img src=x onerror=1>"]}])
        alerts.send_alert_for_session(q, app, SID)
        html = sent[0]["html"]
        assert "<script>" not in html and "<img" not in html and "L<b>" not in html
        assert "&lt;script&gt;" in html

    def test_many_reasons_are_truncated(self, db, sent):
        q, app = db
        seed(q, checks=[{"key": "k", "label": "Numeric", "result": "failed", "reasons": [f"r{i}" for i in range(9)]}])
        alerts.send_alert_for_session(q, app, SID)
        assert "r4" in sent[0]["html"] and "r5" not in sent[0]["html"] and "4 more" in sent[0]["html"]


class TestRecipientRules:
    def test_excluded_hospital_is_skipped_not_emailed(self, db, sent):
        q, app = db
        seed(q, hospital="Test")                                         # in DATA_QC_ALERT_EXCLUDED_HOSPITALS
        assert alerts.send_alert_for_session(q, app, SID).startswith("skipped")
        assert sent == [] and log_row(q)[0] == "skipped"

    def test_unknown_hospital_is_skipped(self, db, sent):
        q, app = db
        seed(q, hospital="Nowhere Clinic")
        assert alerts.send_alert_for_session(q, app, SID).startswith("skipped")
        assert sent == []

    def test_excluded_recipient_domain_is_skipped(self, db, sent, monkeypatch):
        q, app = db
        seed(q)
        monkeypatch.setattr(settings, "DATA_QC_ALERT_EXCLUDED_RECIPIENT_DOMAINS", "hospital.com")
        assert alerts.send_alert_for_session(q, app, SID).startswith("skipped")
        assert sent == []

    def test_test_recipient_redirects_everything_and_shows_banner(self, db, sent, monkeypatch):
        q, app = db
        seed(q, hospital="Test")                                         # would be skipped without the override
        monkeypatch.setattr(settings, "DATA_QC_ALERT_TEST_RECIPIENT", "reviewer@example.com")
        assert alerts.send_alert_for_session(q, app, SID) == "sent"
        assert sent[0]["to"] == "reviewer@example.com"
        assert "TEST MODE" in sent[0]["html"] and "super@test.com" in sent[0]["html"]

    def test_configured_cc_is_applied(self, db, sent, monkeypatch):
        q, app = db
        seed(q)
        monkeypatch.setattr(settings, "DATA_QC_ALERT_CC_EMAILS", "bcs@tanuh.ai")
        alerts.send_alert_for_session(q, app, SID)
        assert sent[0]["cc"] == ["bcs@tanuh.ai"]


class TestPlanAndTemplate:
    def test_preview_plan_sends_nothing(self, db, sent):
        q, app = db
        seed(q)
        plan = alerts.build_plan(q, app, SID)
        assert plan.to_email == "test@hospital.com" and plan.score == 30
        assert sent == [] and log_row(q) is None

    def test_pending_lists_unalerted_low_scores_only(self, db):
        q, app = db
        seed(q, score=20)
        assert SID in [r[0] for r in alerts.pending_sessions(q)]
        seed(q, score=80)
        assert SID not in [r[0] for r in alerts.pending_sessions(q)]

    def test_real_template_only_uses_variables_the_code_provides(self, db):
        q, app = db
        seed(q)
        plan = alerts.build_plan(q, app, SID)
        sql = (REPO / "database/migrations/20261221_add_data_qc_alert_template.sql").read_text()
        used = set(re.findall(r"\{\{(\w+)\}\}", sql))
        assert used - {"login_url"} <= set(plan.variables), used - set(plan.variables)

    def test_migration_quotes_are_balanced(self):
        sql = (REPO / "database/migrations/20261221_add_data_qc_alert_template.sql").read_text()
        body = sql.split("INSERT INTO", 1)[1]
        unescaped = len(re.findall(r"(?<!\\)'", body))
        assert unescaped % 2 == 0


class TestLiveHook:
    def test_hook_triggers_alert_after_qc_is_stored(self, monkeypatch):
        from backend.src.api import public
        calls = []
        monkeypatch.setattr(public.data_qc_alerts, "send_alert_for_session", lambda *a, **k: calls.append(a[2]))
        q, app = TestQSession(), TestSession()
        sid = "qc-alert-hook"
        q.execute(text("INSERT OR REPLACE INTO session_table (session_id, ip_address, session_start_time, questionnaire_version) VALUES (:s,'1','2020-01-01 00:00:00',2)"), {"s": sid})
        q.commit()
        public._record_data_qc(q, app, sid, 2, {"V2_Q03": "5"}, [], {})
        assert calls == [sid]
        for t in ("session_qc_table", "session_table"):
            q.execute(text(f"DELETE FROM {t} WHERE session_id=:s"), {"s": sid})
        q.commit(); q.close(); app.close()

    def test_unsupported_version_triggers_no_alert(self, monkeypatch):
        from backend.src.api import public
        calls = []
        monkeypatch.setattr(public.data_qc_alerts, "send_alert_for_session", lambda *a, **k: calls.append(1))
        q, app = TestQSession(), TestSession()
        public._record_data_qc(q, app, "x", 3, {}, [], {})
        assert calls == []
        q.close(); app.close()
