import datetime
import json

import pydicom
import pytest
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid
import io

from backend.src.core import assessment_qc as aqc
from backend.src.core.assessment_qc import AssessmentInput, FileFacts, ReportFacts, ReportBirads, evaluate_assessment
from backend.src.models.models import AssessmentQC, Attachment, DoctorAssessment
from backend.src.services import assessment_qc_files as files
from backend.src.services import assessment_qc_runner as runner
from backend.tests.conftest import TestSession, TestQSession

ALL_VIEWS = {"mammo_cc_left": "a.dcm", "mammo_cc_right": "b.dcm", "mammo_mlo_left": "c.dcm",
             "mammo_mlo_right": "d.dcm", "mammo_reading": "report.pdf"}


def breast(birads="2", density="B", **kw):
    return {"birads": birads, "density": density, "birads_4_sub": "", **kw}


def good(**over):
    base = dict(right=breast(), left=breast(), doctor_risk_class="Baseline Risk",
                snehitha_category="Baseline Risk", attachments=dict(ALL_VIEWS))
    base.update(over)
    return AssessmentInput(**base)


def facts(side, view, uid, pid="P1", **kw):
    return FileFacts(file_name="x.dcm", size=100, readable=True, laterality=side, view=view,
                     sop_uid=uid, patient_id=pid, study_uid="S1", **kw)


def good_facts():
    return {"mammo_cc_left": facts("L", "CC", "1"), "mammo_cc_right": facts("R", "CC", "2"),
            "mammo_mlo_left": facts("L", "MLO", "3"), "mammo_mlo_right": facts("R", "MLO", "4")}


class TestScoring:
    def test_clean_assessment_passes_with_100(self):
        r = evaluate_assessment(good())
        assert r.score == 100 and r.status == "Passed" and not r.failed

    def test_file_checks_are_not_applicable_when_files_not_inspected(self):
        r = evaluate_assessment(good())
        for k in ("dicom_view_match", "dicom_no_duplicates", "dicom_same_study", "report_birads_match"):
            assert r.checks[k] is None

    def test_score_is_percentage_of_applicable_checks(self):
        r = evaluate_assessment(good(right=breast(birads="")))
        assert r.status == "Review" and r.score < 100
        assert r.passed_checks + len(r.failed) == r.total_checks
        assert r.score == round(100 * r.passed_checks / r.total_checks)

    def test_checks_payload_lists_every_check(self):
        payload = aqc.checks_payload(evaluate_assessment(good()))
        assert [c["key"] for c in payload] == list(aqc.CHECK_LABELS)
        assert {c["result"] for c in payload} <= {"passed", "failed", "na"}


class TestBirads:
    def test_missing_birads_or_density_fails(self):
        r = evaluate_assessment(good(right=breast(birads=""), left=breast(density="")))
        assert r.checks["birads_complete"] is False
        reasons = " ".join(r.details["birads_complete"])
        assert "Right breast BIRADS" in reasons and "Left breast density" in reasons

    def test_birads4_needs_subcategory(self):
        r = evaluate_assessment(good(right=breast(birads="4", masses=True), doctor_risk_class="Significant Risk"))
        assert r.checks["birads4_subcategory"] is False
        r = evaluate_assessment(good(right=breast(birads="4", birads_4_sub="4B", masses=True), doctor_risk_class="Significant Risk"))
        assert r.checks["birads4_subcategory"] is True

    def test_birads4_subcategory_na_without_birads4(self):
        assert evaluate_assessment(good()).checks["birads4_subcategory"] is None

    def test_suspicious_calcification_with_birads2_fails(self):
        r = evaluate_assessment(good(right=breast(calcification=True, calcification_type="suspicious")))
        assert r.checks["birads_findings_consistent"] is False
        assert "suspicious" in r.details["birads_findings_consistent"][0]

    def test_malignant_node_with_birads1_fails(self):
        r = evaluate_assessment(good(left=breast(birads="1", lymph_nodes=True, lymph_nodes_type="malignant")))
        assert r.checks["birads_findings_consistent"] is False

    def test_birads1_with_any_finding_fails_but_birads2_benign_mass_ok(self):
        assert evaluate_assessment(good(right=breast(birads="1", masses=True))).checks["birads_findings_consistent"] is False
        assert evaluate_assessment(good(right=breast(birads="2", masses=True))).checks["birads_findings_consistent"] is True

    def test_birads5_without_findings_fails(self):
        r = evaluate_assessment(good(right=breast(birads="5"), doctor_risk_class="High Risk"))
        assert r.checks["birads_findings_consistent"] is False

    def test_birads0_is_not_checked_for_findings(self):
        r = evaluate_assessment(good(right=breast(birads="0"), left=breast(birads="0")))
        assert r.checks["birads_findings_consistent"] is None


class TestUploads:
    def test_missing_views_and_report(self):
        r = evaluate_assessment(good(attachments={"mammo_cc_left": "a.dcm"}))
        assert r.checks["views_uploaded"] is False and "MLO Right" in r.details["views_uploaded"][0]
        assert r.checks["report_uploaded"] is False

    def test_non_dcm_extension_fails_validity(self):
        att = dict(ALL_VIEWS, mammo_cc_left="scan.jpg")
        r = evaluate_assessment(good(attachments=att))
        assert r.checks["dicom_valid"] is False and "CC Left" in r.details["dicom_valid"][0]

    def test_empty_and_unreadable_files_fail(self):
        f = good_facts()
        f["mammo_cc_left"] = FileFacts(size=0, readable=False)
        f["mammo_cc_right"] = FileFacts(size=50, readable=False)
        r = evaluate_assessment(good(file_facts=f))
        assert r.checks["dicom_valid"] is False
        assert any("empty" in x for x in r.details["dicom_valid"]) and any("could not be read" in x for x in r.details["dicom_valid"])

    def test_view_slot_must_match_dicom_tags(self):
        f = good_facts()
        f["mammo_cc_left"] = facts("R", "CC", "1")           # right breast uploaded in the left slot
        r = evaluate_assessment(good(file_facts=f))
        assert r.checks["dicom_view_match"] is False and "CC Left" in r.details["dicom_view_match"][0]
        f["mammo_cc_left"] = facts("L", "MLO", "1")
        assert evaluate_assessment(good(file_facts=f)).checks["dicom_view_match"] is False

    def test_matching_tags_pass_and_untagged_files_are_not_applicable(self):
        assert evaluate_assessment(good(file_facts=good_facts())).checks["dicom_view_match"] is True
        untagged = {s: facts(None, None, str(i)) for i, s in enumerate(aqc.VIEW_SLOTS)}
        assert evaluate_assessment(good(file_facts=untagged)).checks["dicom_view_match"] is None

    def test_same_image_in_two_views_fails(self):
        f = good_facts()
        f["mammo_mlo_left"] = facts("L", "MLO", "1")          # same SOP UID as CC left
        r = evaluate_assessment(good(file_facts=f))
        assert r.checks["dicom_no_duplicates"] is False and "same image" in r.details["dicom_no_duplicates"][0]

    def test_duplicate_detected_by_md5_when_no_sop_uid(self):
        f = {s: FileFacts(size=9, readable=True, md5="abc") for s in aqc.VIEW_SLOTS}
        assert evaluate_assessment(good(file_facts=f)).checks["dicom_no_duplicates"] is False

    def test_different_patient_ids_fail_but_different_study_same_patient_ok(self):
        f = good_facts()
        f["mammo_cc_right"] = facts("R", "CC", "2", pid="OTHER")
        assert evaluate_assessment(good(file_facts=f)).checks["dicom_same_study"] is False
        f = good_facts()
        f["mammo_cc_right"].study_uid = "S2"
        assert evaluate_assessment(good(file_facts=f)).checks["dicom_same_study"] is True


class TestReportParsing:
    def test_per_side_birads_and_subcategory(self):
        r = aqc.parse_report_text("Right breast: BI-RADS 4A. Left breast: BIRADS category 2. Density type B")
        assert r.readable
        assert (r.birads["right"].number, r.birads["right"].sub) == (4, "A")
        assert r.birads["left"].number == 2 and r.birads["overall"].number == 4
        assert r.densities == ["B"]

    def test_overall_only_and_bilateral(self):
        assert aqc.parse_report_text("IMPRESSION: BIRADS 3, probably benign finding.").birads["overall"].number == 3
        r = aqc.parse_report_text("Bilateral BI-RADS 1. No suspicious abnormality seen in either breast.")
        assert r.birads["right"].number == 1 and r.birads["left"].number == 1

    def test_density_phrases(self):
        r = aqc.parse_report_text("The breasts are heterogeneously dense which may obscure small masses. BI-RADS 2.")
        assert r.densities == ["C"]

    def test_too_short_or_empty_text_is_unreadable(self):
        assert not aqc.parse_report_text("").readable
        assert not aqc.parse_report_text("ok").readable


class TestReportMatching:
    def report(self, **birads):
        return ReportFacts(readable=True, birads={k: ReportBirads(*v) for k, v in birads.items()}, densities=["B"])

    def test_matching_per_side_passes(self):
        r = evaluate_assessment(good(report=self.report(right=(2, ""), left=(2, ""), overall=(2, ""))))
        assert r.checks["report_birads_match"] is True and r.checks["report_density_match"] is True

    def test_per_side_mismatch_fails_with_reason(self):
        r = evaluate_assessment(good(right=breast(birads="3"), doctor_risk_class="Evident Risk",
                                     report=self.report(right=(2, ""), overall=(2, ""))))
        assert r.checks["report_birads_match"] is False
        assert "Right breast: entered BIRADS 3, mammography report says BIRADS 2" in r.details["report_birads_match"][0]

    def test_birads4_subcategory_mismatch(self):
        r = evaluate_assessment(good(right=breast(birads="4", birads_4_sub="4A", masses=True), doctor_risk_class="Significant Risk",
                                     report=self.report(right=(4, "C"), overall=(4, "C"))))
        assert r.checks["report_birads_match"] is False

    def test_overall_report_value_compares_with_highest_entered(self):
        rep = self.report(overall=(3, ""))
        assert evaluate_assessment(good(right=breast(birads="3"), left=breast(birads="1"), doctor_risk_class="Evident Risk", report=rep)).checks["report_birads_match"] is True
        assert evaluate_assessment(good(report=rep)).checks["report_birads_match"] is False

    def test_density_mismatch(self):
        rep = self.report(overall=(2, ""))
        rep.densities = ["D"]
        r = evaluate_assessment(good(report=rep))
        assert r.checks["report_density_match"] is False

    def test_unreadable_report_is_neutral_not_a_failure(self):
        r = evaluate_assessment(good(report=ReportFacts(readable=False)))
        assert r.checks["report_birads_match"] is None and r.checks["report_density_match"] is None
        assert r.score == 100


class TestRisk:
    def test_risk_class_far_from_birads_fails(self):
        r = evaluate_assessment(good(right=breast(birads="5", masses=True), doctor_risk_class="Baseline Risk", snehitha_category="Baseline Risk"))
        assert r.checks["risk_birads_consistent"] is False

    def test_one_level_apart_is_tolerated(self):
        r = evaluate_assessment(good(doctor_risk_class="Evident Risk", snehitha_category="Evident Risk"))
        assert r.checks["risk_birads_consistent"] is True

    def test_far_from_snehitha_fails_three_levels_only(self):
        assert evaluate_assessment(good(doctor_risk_class="High Risk", snehitha_category="Baseline Risk")).checks["risk_snehitha_consistent"] is False
        assert evaluate_assessment(good(doctor_risk_class="Significant Risk", snehitha_category="Baseline Risk")).checks["risk_snehitha_consistent"] is True

    def test_missing_risk_class_is_not_applicable(self):
        r = evaluate_assessment(good(doctor_risk_class=None))
        assert r.checks["risk_birads_consistent"] is None and r.checks["risk_snehitha_consistent"] is None


def make_dicom(laterality="L", view="CC", patient_id="P1", sop=None) -> bytes:
    meta = FileMetaDataset()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.1.2"
    sop = sop or generate_uid()
    meta.MediaStorageSOPInstanceUID = sop
    ds = FileDataset(None, {}, file_meta=meta, preamble=b"\0" * 128)
    ds.SOPInstanceUID = sop
    ds.PatientID = patient_id
    ds.StudyInstanceUID = "1.2.3"
    ds.ImageLaterality = laterality
    ds.ViewPosition = view
    buf = io.BytesIO()
    pydicom.dcmwrite(buf, ds, enforce_file_format=True)
    return buf.getvalue()


class TestDicomHeader:
    def test_reads_laterality_view_and_ids(self):
        f = files.dicom_facts_from_bytes(make_dicom("R", "MLO", "PAT9", sop="1.9.9"), "x.dcm")
        assert (f.readable, f.laterality, f.view, f.patient_id, f.sop_uid) == (True, "R", "MLO", "PAT9", "1.9.9")

    def test_garbage_is_unreadable(self):
        assert files.dicom_facts_from_bytes(b"not a dicom file at all" * 10, "x.dcm").readable is False

    def test_parse_gcs_url(self):
        assert files.parse_gcs_url("gs://bkt/a/b.dcm") == ("bkt", "a/b.dcm")
        assert files.parse_gcs_url("https://x") is None


@pytest.fixture
def dbs():
    app, q = TestSession(), TestQSession()
    app.query(AssessmentQC).delete()
    app.query(Attachment).delete()
    app.query(DoctorAssessment).delete()
    app.commit()
    yield app, q
    app.query(AssessmentQC).delete()
    app.query(Attachment).delete()
    app.query(DoctorAssessment).delete()
    app.commit()
    app.close(); q.close()


def seed_assessment(app, sid="subject_90001", **cols):
    a = DoctorAssessment(patient_session_id=sid, hospital_id="clinic_00001", doctor_id=1, **cols)
    app.add(a)
    app.commit()
    return a


class TestRunner:
    def test_stores_result_and_upserts(self, dbs):
        app, q = dbs
        a = seed_assessment(app, clinical_findings={"right": breast(), "left": breast()}, doctor_risk_class="Baseline Risk")
        res = runner.run_assessment_qc(app, q, a.patient_session_id, inspect_files=False)
        row = app.get(AssessmentQC, a.patient_session_id)
        assert row.qc_score == res.score and row.qc_status == res.status
        assert any(c["key"] == "views_uploaded" and c["result"] == "failed" for c in json.loads(row.checks_json))
        first_ts = row.updated_at
        runner.run_assessment_qc(app, q, a.patient_session_id, inspect_files=False)
        assert app.query(AssessmentQC).count() == 1 and app.get(AssessmentQC, a.patient_session_id).updated_at >= first_ts

    def test_flat_columns_are_used_when_findings_json_is_missing(self, dbs):
        app, q = dbs
        a = seed_assessment(app, mammo_birads="3", mammo_density="B", us_biopsy_birads="2", us_biopsy_density="B")
        res = runner.run_assessment_qc(app, q, a.patient_session_id, inspect_files=False)
        assert res.checks["birads_complete"] is True

    def test_no_assessment_returns_none(self, dbs):
        app, q = dbs
        assert runner.run_assessment_qc(app, q, "subject_none", inspect_files=False) is None

    def test_attachments_feed_upload_checks(self, dbs):
        app, q = dbs
        a = seed_assessment(app, clinical_findings={"right": breast(), "left": breast()})
        for t, n in ALL_VIEWS.items():
            app.add(Attachment(assessment_id=a.id, file_type=t, file_name=n, storage_url=f"gs://b/{n}"))
        app.commit()
        res = runner.run_assessment_qc(app, q, a.patient_session_id, inspect_files=False)
        assert res.checks["views_uploaded"] is True and res.checks["report_uploaded"] is True

    def test_background_entry_point_never_raises(self, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("db down")
        monkeypatch.setattr(runner, "run_assessment_qc", boom)
        runner.run_in_background("subject_x")      # must not raise


# --- API: save hook + endpoints ------------------------------------------------
from sqlalchemy import text
from backend.tests.conftest import get_token

API_SID = "aqc-api-1"


@pytest.fixture
def api_session(dbs):
    q = TestQSession()
    q.execute(text("INSERT OR REPLACE INTO session_table (session_id, ip_address, session_start_time, snehita_lifetime_risk, risk_category, questionnaire_version) VALUES (:s,'1','2026-12-28 10:00:00','0.1','Baseline Risk',2)"), {"s": API_SID})
    q.commit()
    yield
    q.execute(text("DELETE FROM session_table WHERE session_id = :s"), {"s": API_SID})
    q.commit()
    q.close()


class TestAssessmentQCApi:
    def _save(self, client, **over):
        form = {"patient_session_id": API_SID, "mammo_birads": "2", "mammo_density": "B",
                "us_biopsy_birads": "2", "us_biopsy_density": "B", "doctor_risk_class": "Baseline Risk",
                "clinical_findings": json.dumps({"right": breast(), "left": breast()})}
        form.update(over)
        h = {"Authorization": f"Bearer {get_token('Clinician', 'doctor@test.com', 'clinic_00001')}"}
        return client.post("/api/v1/patient/assessment", data=form, headers=h)

    def test_saving_an_assessment_records_qc_without_affecting_the_save(self, client, api_session):
        res = self._save(client)
        assert res.status_code == 200
        row = TestSession().get(AssessmentQC, API_SID)
        assert row is not None and row.qc_status in ("Passed", "Review")
        keys = {c["key"]: c["result"] for c in json.loads(row.checks_json)}
        assert keys["birads_complete"] == "passed" and keys["views_uploaded"] == "failed"

    def test_save_with_everything_empty_still_succeeds_and_is_scored(self, client, api_session):
        res = self._save(client, mammo_birads="", mammo_density="", us_biopsy_birads="", us_biopsy_density="",
                         doctor_risk_class="", clinical_findings="")
        assert res.status_code == 200                       # Manipal-style: nothing is mandatory
        row = TestSession().get(AssessmentQC, API_SID)
        assert row is not None and row.qc_score < 100

    def test_resaving_updates_the_same_row(self, client, api_session):
        self._save(client)
        self._save(client, mammo_birads="")
        assert TestSession().query(AssessmentQC).filter_by(patient_session_id=API_SID).count() == 1

    def test_test_hospital_sees_details(self, client, api_session):
        self._save(client)
        h = {"Authorization": f"Bearer {get_token('Admin', 'admin@test.com', 'clinic_00002')}"}
        res = client.get(f"/api/v1/doctor/sessions/{API_SID}/assessment-qc", headers=h)
        assert res.status_code == 200
        body = res.json()
        assert {"score", "status", "passed_checks", "total_checks", "checks"} <= set(body)
        assert len(body["checks"]) == len(aqc.CHECK_LABELS)

    def test_other_hospital_forbidden_and_unauthenticated_rejected(self, client, api_session):
        self._save(client)
        h = {"Authorization": f"Bearer {get_token('Doctor', 'doctor@test.com', 'clinic_00001')}"}
        assert client.get(f"/api/v1/doctor/sessions/{API_SID}/assessment-qc", headers=h).status_code == 403
        assert client.get(f"/api/v1/doctor/sessions/{API_SID}/assessment-qc").status_code == 401

    def test_unknown_session_is_404(self, client):
        h = {"Authorization": f"Bearer {get_token('Admin', 'admin@test.com', 'clinic_00002')}"}
        assert client.get("/api/v1/doctor/sessions/nope/assessment-qc", headers=h).status_code == 404

    def test_list_summary_helper(self, client, api_session):
        from backend.src.api.doctor import _get_assessment_qc_summaries
        self._save(client)
        s = _get_assessment_qc_summaries(TestSession(), [API_SID, "other"])
        assert set(s) == {API_SID} and s[API_SID]["assessment_qc_status"] in ("Passed", "Review")


class TestLabelsNameTheReport:
    def test_labels_say_mammography(self):
        assert "mammography report" in aqc.CHECK_LABELS["report_birads_match"]
        assert "mammography report" in aqc.CHECK_LABELS["report_density_match"]

    def test_api_shows_current_labels_for_old_stored_rows(self, client, api_session):
        row = AssessmentQC(patient_session_id=API_SID, assessment_id=1, qc_score=50, qc_status="Review",
                           passed_checks=1, total_checks=2, updated_at=datetime.datetime.utcnow(),
                           checks_json=json.dumps([{"key": "report_birads_match", "label": "old wording", "result": "failed", "reasons": []}]))
        db = TestSession(); db.add(row); db.commit(); db.close()
        h = {"Authorization": f"Bearer {get_token('Admin', 'admin@test.com', 'clinic_00002')}"}
        label = client.get(f"/api/v1/doctor/sessions/{API_SID}/assessment-qc", headers=h).json()["checks"][0]["label"]
        assert label == aqc.CHECK_LABELS["report_birads_match"]
        db = TestSession(); db.query(AssessmentQC).delete(); db.commit(); db.close()
