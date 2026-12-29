-- Automatic QC result per saved doctor assessment (BIRADS / uploads / report match / risk).
-- Written in the background after POST /api/v1/patient/assessment; shown only to
-- Test / Tanuh Foundation logins in the clinician view ("Assessment QC" column).
USE `bcd_application2`;

CREATE TABLE IF NOT EXISTS assessment_qc_table (
    patient_session_id VARCHAR(36) NOT NULL PRIMARY KEY,
    assessment_id INT NOT NULL,
    qc_score INT NOT NULL,
    qc_status VARCHAR(10) NOT NULL,
    passed_checks INT NOT NULL,
    total_checks INT NOT NULL,
    checks_json LONGTEXT NOT NULL,
    updated_at DATETIME NOT NULL,
    INDEX idx_assessment_qc_status (qc_status)
);
