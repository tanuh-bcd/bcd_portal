"""Tests for automatic Data QC (questionnaire v2): scoring, storage and API visibility."""
import json
import datetime
import pytest
from sqlalchemy import text

from backend.src.core import data_qc
from backend.src.core.data_qc import QuestionDef, evaluate_session, checks_payload
from backend.src.api.public import _record_data_qc
from backend.tests.conftest import TestQSession, TestSession, get_token

DEFS = {
    "V2_Q01": QuestionDef("V2_Q01", "text_field"),
    "V2_Q02": QuestionDef("V2_Q02", "text_field"),
    "V2_Q03": QuestionDef("V2_Q03", "numbers_only", "number", True, 18, 120),
    "V2_Q04": QuestionDef("V2_Q04", "numbers_only", "number", True, 100, 300),
    "V2_Q05": QuestionDef("V2_Q05", "numbers_only", "number", True, 30, 500),
    "V2_Q09": QuestionDef("V2_Q09", "option", "radio", True, options=["Yes", "No"]),
    "V2_Q13": QuestionDef("V2_Q13", "option", "radio", True, options=["Yes", "No"]),
    "V2_Q11A": QuestionDef("V2_Q11A", "numbers_only", "number", False, 8, 30),
    "V2_Q13A": QuestionDef("V2_Q13A", "numbers_only", "number", False, 0, 120,
                           parent_key="V2_Q13", trigger_answer="Yes"),
}
GOOD = {"V2_Q01": "SUBJ001", "V2_Q02": "Test", "V2_Q03": "40", "V2_Q04": "160", "V2_Q05": "60",
        "V2_Q09": "No", "V2_Q13": "No", "V2_Q11A": "13"}
T0 = datetime.datetime(2026, 12, 19, 10, 0, 0)
T1 = T0 + datetime.timedelta(minutes=5)


def run(answers, **kw):
    kw.setdefault("start_time", T0)
    kw.setdefault("end_time", T1)
    kw.setdefault("registered_hospitals", {"Test"})
    return evaluate_session(answers, DEFS, **kw)


class TestScoring:
    def test_clean_submission_passes_100(self):
        r = run(GOOD)
        assert r.score == 100 and r.status == "Passed" and not r.failed

    def test_not_applicable_checks_are_skipped(self):
        r = run(GOOD)
        assert r.checks["text_quality"] is None   # no free-text questions answered
        assert r.checks["parity_consistent"] is True  # "No" births, no counts

    def test_missing_required(self):
        a = {k: v for k, v in GOOD.items() if k != "V2_Q04"}
        r = run(a, start_time=datetime.datetime(2026, 12, 19), end_time=datetime.datetime(2026, 12, 19, 0, 5))
        assert r.checks["required_complete"] is False
        assert r.score < 100 and r.status == "Review"

    def test_numeric_out_of_range_reason_has_value(self):
        r = run({**GOOD, "V2_Q04": "450"}, question_text={"V2_Q04": "Height?"})
        assert r.checks["numeric_valid"] is False
        assert "Height?" in r.details["numeric_valid"][0] and "450" in r.details["numeric_valid"][0]

    def test_invalid_option(self):
        assert run({**GOOD, "V2_Q09": "Maybe"}).checks["valid_options"] is False

    def test_hidden_question_answers_not_scored(self):
        assert "conditional_logic" not in run({**GOOD, "V2_Q13A": "2"}).checks

    def test_trigger_uses_pipe_separator(self):
        defs = {**DEFS, "V2_Q13A": QuestionDef("V2_Q13A", "numbers_only", "number", True, 0, 120,
                                               parent_key="V2_Q13", trigger_answer="Yes|Maybe")}
        n0 = datetime.datetime(2026, 12, 19)
        r = evaluate_session({**GOOD, "V2_Q13": "Yes"}, defs, n0, n0 + datetime.timedelta(minutes=5), {"Test"})
        assert r.checks["required_complete"] is False   # visible + required + missing

    def test_frontend_required_only_for_new_sessions(self):
        defs = {**DEFS, "V2_Q11B": QuestionDef("V2_Q11B", "numbers_only", "number_or_unknown", False, 20, 100)}
        old = evaluate_session(GOOD, defs, datetime.datetime(2026, 12, 1), datetime.datetime(2026, 12, 1, 0, 5), {"Test"})
        new = evaluate_session(GOOD, defs, datetime.datetime(2026, 12, 19), datetime.datetime(2026, 12, 19, 0, 5), {"Test"})
        assert old.checks["required_complete"] is None   # cannot be judged for pre-change sessions
        assert new.checks["required_complete"] is False

    def test_legacy_option_range_and_sentinels_accepted(self):
        r = run({**GOOD, "V2_Q04": "I don't know", "V2_Q05": "Less than 25"})
        assert r.checks["numeric_valid"] is True

    def test_checkbox_values_containing_commas(self):
        defs = {**DEFS, "V2_Q50": QuestionDef("V2_Q50", "option", "checkbox", False,
                                              options=["Ultrasound, Mammogram", "Biopsy"])}
        ok = evaluate_session({**GOOD, "V2_Q50": "Ultrasound, Mammogram, Biopsy"}, defs, T0, T1, {"Test"})
        bad = evaluate_session({**GOOD, "V2_Q50": "Ultrasound, Xray"}, defs, T0, T1, {"Test"})
        assert ok.checks["valid_options"] is True and bad.checks["valid_options"] is False

    def test_nil_and_na_are_not_junk_text(self):
        defs = {**DEFS, "V2_Q60": QuestionDef("V2_Q60", "text_field")}
        assert evaluate_session({**GOOD, "V2_Q60": "Nil"}, defs, T0, T1, {"Test"}).checks["text_quality"] is True
        assert evaluate_session({**GOOD, "V2_Q60": "sdfghjk"}, defs, T0, T1, {"Test"}).checks["text_quality"] is False

    def test_unknown_key(self):
        assert run({**GOOD, "V1_X": "1"}).checks["known_questions"] is False

    def test_implausible_bmi(self):
        r = run({**GOOD, "V2_Q04": "100", "V2_Q05": "300"})
        assert r.checks["bmi_plausible"] is False

    def test_menarche_above_age(self):
        r = run({**GOOD, "V2_Q11A": "50"})
        assert r.checks["menarche_plausible"] is False

    def test_parity_inconsistent(self):
        r = run({**GOOD, "V2_Q13": "Yes", "V2_Q13A": "1", "V2_Q13B": "2"})
        assert r.checks["parity_consistent"] is False

    def test_too_fast(self):
        r = run(GOOD, end_time=T0 + datetime.timedelta(seconds=5))
        assert r.checks["completion_time"] is False

    def test_duplicate_and_placeholder_subject_id(self):
        assert run(GOOD, duplicate_subject_id=True).checks["subject_id_valid"] is False
        assert run({**GOOD, "V2_Q01": "test"}).checks["subject_id_valid"] is False

    def test_unregistered_institute(self):
        assert run({**GOOD, "V2_Q02": "Nowhere"}).checks["institute_valid"] is False

    def test_score_is_percentage_of_applicable(self):
        r = run({**GOOD, "V2_Q04": "450"})  # numeric_valid + bmi? bmi check uses 450cm -> implausible too
        assert r.score == round(100 * r.passed_checks / r.total_checks)

    def test_payload_covers_all_checks(self):
        rows = checks_payload(run(GOOD))
        assert {c["key"] for c in rows} == set(data_qc.CHECK_LABELS)
        assert {c["result"] for c in rows} <= {"passed", "failed", "na"}


def _seed_q_session(sid, hospital, score=None, status="Passed", checks=None):
    db = TestQSession()
    db.execute(text("INSERT OR REPLACE INTO session_table (session_id, ip_address, session_start_time, snehita_lifetime_risk, risk_category, questionnaire_version) VALUES (:s,'1','2026-12-19 10:00:00','0.1','Baseline Risk',2)"), {"s": sid})
    db.execute(text("INSERT OR REPLACE INTO session_data_table (session_data_id, session_id, question, answer, created_at, question_key, questionnaire_version) VALUES (:d,:s,'Inst',:h,'2026-12-19 10:00:01','V2_Q02',2)"), {"d": "d-" + sid, "s": sid, "h": hospital})
    if score is not None:
        db.execute(text("INSERT OR REPLACE INTO session_qc_table (session_id, questionnaire_version, qc_score, qc_status, passed_checks, total_checks, checks_json) VALUES (:s,2,:sc,:st,12,13,:c)"),
                   {"s": sid, "sc": score, "st": status, "c": json.dumps(checks or [{"key": "age_plausible", "label": "Age", "result": "failed", "reasons": ["Age entered: 5"]}])})
    db.commit()
    db.close()


@pytest.fixture
def qc_sessions():
    _seed_q_session("qc-test-1", "Test", score=92, status="Review")
    _seed_q_session("qc-hosp-1", "TestHospital", score=92, status="Review")
    yield
    db = TestQSession()
    for t in ("session_qc_table", "session_data_table", "session_table"):
        db.execute(text(f"DELETE FROM {t} WHERE session_id IN ('qc-test-1','qc-hosp-1')"))
    db.commit()
    db.close()


class TestQCApi:
    def test_test_hospital_sees_qc_detail(self, client, seed_hospital_and_user, qc_sessions):
        h = {"Authorization": f"Bearer {get_token('Admin', 'admin@test.com', 'clinic_00002')}"}
        res = client.get("/api/v1/doctor/sessions/qc-test-1/qc", headers=h)
        assert res.status_code == 200
        assert res.json()["score"] == 92 and res.json()["checks"][0]["result"] == "failed"

    def test_other_hospital_forbidden(self, client, seed_hospital_and_user, qc_sessions):
        h = {"Authorization": f"Bearer {get_token('Doctor', 'doctor@test.com', 'clinic_00001')}"}
        assert client.get("/api/v1/doctor/sessions/qc-hosp-1/qc", headers=h).status_code == 403

    def test_visibility_rule_by_hospital(self, seed_hospital_and_user):
        from backend.src.api.doctor import _can_view_data_qc
        app_db = TestSession()
        assert _can_view_data_qc(app_db, {"hospital_id": "clinic_00002"}) is True    # Test
        assert _can_view_data_qc(app_db, {"hospital_id": "clinic_00001"}) is False   # TestHospital
        assert _can_view_data_qc(app_db, {}) is False
        app_db.close()

    def test_summaries_for_list(self, qc_sessions):
        from backend.src.api.doctor import _get_data_qc_summaries
        db = TestQSession()
        out = _get_data_qc_summaries(db, ["qc-test-1", "missing"])
        db.close()
        assert out == {"qc-test-1": {"data_qc_score": 92, "data_qc_status": "Review"}}

    def test_qc_not_found(self, client, seed_hospital_and_user):
        h = {"Authorization": f"Bearer {get_token('Admin', 'admin@test.com', 'clinic_00002')}"}
        assert client.get("/api/v1/doctor/sessions/nope/qc", headers=h).status_code == 404

    def test_qc_requires_auth(self, client):
        assert client.get("/api/v1/doctor/sessions/x/qc").status_code == 401


class TestRecordOnSubmit:
    def test_record_stores_result(self):
        db, app_db = TestQSession(), TestSession()
        sid = "qc-record-1"
        db.execute(text("INSERT OR REPLACE INTO session_table (session_id, ip_address, session_start_time, questionnaire_version) VALUES (:s,'1','2020-01-01 00:00:00',2)"), {"s": sid})
        db.commit()
        _record_data_qc(db, app_db, sid, 2, {"V2_Q03": "5"}, [], {})
        row = db.execute(text("SELECT qc_score, qc_status, checks_json FROM session_qc_table WHERE session_id=:s"), {"s": sid}).fetchone()
        assert row is not None and row[1] in ("Passed", "Review")
        assert any(c["key"] == "age_plausible" and c["result"] == "failed" for c in json.loads(row[2]))
        db.execute(text("DELETE FROM session_qc_table WHERE session_id=:s"), {"s": sid})
        db.execute(text("DELETE FROM session_table WHERE session_id=:s"), {"s": sid})
        db.commit()
        db.close(); app_db.close()

    def test_unsupported_version_not_scored(self):
        db, app_db = TestQSession(), TestSession()
        _record_data_qc(db, app_db, "qc-v3", 3, {"Q1": "5"}, [], {})
        assert db.execute(text("SELECT COUNT(*) FROM session_qc_table WHERE session_id='qc-v3'")).scalar() == 0
        db.close(); app_db.close()

    def test_v1_live_submission_is_scored_with_legacy_keys(self):
        db, app_db = TestQSession(), TestSession()
        sid = "qc-v1-live"
        db.execute(text("INSERT OR REPLACE INTO session_table (session_id, ip_address, session_start_time, questionnaire_version) VALUES (:s,'1','2020-01-01 00:00:00',1)"), {"s": sid})
        db.commit()
        _record_data_qc(db, app_db, sid, 1, {"Q1": "5", "Q44": "SUBJ-1"}, [], {})   # age 5 -> implausible
        row = db.execute(text("SELECT checks_json FROM session_qc_table WHERE session_id=:s"), {"s": sid}).fetchone()
        assert row is not None
        assert any(c["key"] == "age_plausible" and c["result"] == "failed" for c in json.loads(row[0]))
        db.execute(text("DELETE FROM session_qc_table WHERE session_id=:s"), {"s": sid})
        db.execute(text("DELETE FROM session_table WHERE session_id=:s"), {"s": sid})
        db.commit()
        db.close(); app_db.close()


class TestVersion1:
    V1_DEFS = {
        "V1_Q001": QuestionDef("V1_Q001", "text_field"),
        "V1_Q003": QuestionDef("V1_Q003", "numbers_only", "number", True, 18, 120),
        "V1_Q004": QuestionDef("V1_Q004", "numbers_only", "number", True, 100, 300),
        "V1_Q005": QuestionDef("V1_Q005", "numbers_only", "number", True, 30, 500),
        "V1_Q007": QuestionDef("V1_Q007", "option", "radio", True, options=["Below 1 lakh"]),
    }

    def v1(self, answers, **kw):
        kw.setdefault("start_time", T0)
        kw.setdefault("end_time", T1)
        kw.setdefault("registered_hospitals", {"Test"})
        return evaluate_session(answers, self.V1_DEFS, version=1, **kw)

    def test_resolve_by_text_alias_and_legacy_key(self):
        idx = {**data_qc.V1_TEXT_ALIASES, "what is your current age?": "V1_Q003"}   # as build_v1_text_index does
        rows = [(None, "What is your current age?", "30"),
                (None, "Enter your Patient ID(if any, else leave):", "S025"),
                (None, "Institute Name", "Test"),
                ("Q1", "ignored", "99"),               # legacy key maps to the same V1 key; first wins
                (None, "some retired question", "x")]  # unmappable -> dropped
        out = data_qc.resolve_v1_answers(rows, idx)
        assert out == {"V1_Q003": "30", "V1_Q001": "S025", "V1_HOSPITAL": "Test"}

    def test_clean_v1_session_passes(self):
        r = self.v1({"V1_Q001": "S0001", "V1_Q003": "40", "V1_Q004": "160", "V1_Q005": "60", "V1_HOSPITAL": "Test"})
        assert r.score == 100

    def test_v1_option_wording_is_not_judged(self):
        r = self.v1({"V1_Q001": "S0001", "V1_Q007": "Between 2,00,000 and 5,00,000 per annum"})
        assert r.checks["valid_options"] is None and r.checks["required_complete"] is None

    def test_v1_bad_height_is_flagged(self):
        r = self.v1({"V1_Q001": "S0001", "V1_Q004": "353"})
        assert r.checks["numeric_valid"] is False

    def test_v1_birth_no_with_children(self):
        r = self.v1({"V1_Q017": "No", "V1_Q018": "2"})
        assert r.checks["parity_consistent"] is False


class TestNonAnswersAndModelInputs:
    def many_unknown(self, n):
        extra = {f"V2_X{i}": "I don't know" for i in range(n)}
        defs = {**DEFS, **{k: QuestionDef(k, "option", "radio", False, options=["Yes", "No", "I don't know"]) for k in extra}}
        return evaluate_session({**GOOD, **extra}, defs, T0, T1, {"Test"})

    def test_few_unknowns_are_fine(self):
        assert self.many_unknown(2).checks["unknown_share"] is True

    def test_mostly_unknown_is_flagged(self):
        r = self.many_unknown(12)          # 12 of 19 answered
        assert r.checks["unknown_share"] is False
        assert "I don't know" in r.details["unknown_share"][0]

    def test_not_applicable_is_not_a_non_answer(self):
        extra = {f"V2_X{i}": "Not applicable" for i in range(12)}
        defs = {**DEFS, **{k: QuestionDef(k, "option", "radio", False, options=["Not applicable"]) for k in extra}}
        assert evaluate_session({**GOOD, **extra}, defs, T0, T1, {"Test"}).checks["unknown_share"] is True

    def test_model_input_unknown_or_blank_flagged(self):
        r = run({**GOOD, "V2_Q11A": "I don't know"})
        assert r.checks["ai_inputs_usable"] is False
        assert any("first period" in x for x in r.details["ai_inputs_usable"])
        a = {k: v for k, v in GOOD.items() if k != "V2_Q11A"}
        assert run(a).checks["ai_inputs_usable"] is False

    def test_conditional_model_inputs_only_when_visible(self):
        assert run(GOOD).checks["ai_inputs_usable"] is True    # births = No: first-birth age not needed
        r = run({**GOOD, "V2_Q13": "Yes"})                      # births = Yes: first-birth age + breastfeeding needed
        assert r.checks["ai_inputs_usable"] is False
        assert len(r.details["ai_inputs_usable"]) == 2

    def test_event_age_above_current_age(self):
        r = run({**GOOD, "V2_Q11B": "60"})                      # menopause at 60, current age 40
        assert r.checks["ages_consistent"] is False

    def test_first_birth_before_first_period(self):
        r = run({**GOOD, "V2_Q13": "Yes", "V2_Q13_AGE_FIRST_BIRTH": "10", "V2_Q11A": "13"})
        assert r.checks["ages_consistent"] is False

    def test_implausible_pregnancy_count(self):
        r = run({**GOOD, "V2_Q13": "Yes", "V2_Q13A": "20"})
        assert r.checks["ages_consistent"] is False

    def test_new_checks_not_applied_to_v1(self):
        r = evaluate_session({"V1_Q001": "S0001"}, {"V1_Q001": QuestionDef("V1_Q001", "text_field")},
                             T0, T1, {"Test"}, version=1)
        assert r.checks["unknown_share"] is None and r.checks["ai_inputs_usable"] is None and r.checks["ages_consistent"] is None

    def test_legacy_range_label_is_a_usable_model_input(self):
        r = run({**GOOD, "V2_Q13": "Yes", "V2_Q13_AGE_FIRST_BIRTH": "25 to 29", "V2_Q13E": "Less than 24 months"})
        assert r.checks["ai_inputs_usable"] is True
