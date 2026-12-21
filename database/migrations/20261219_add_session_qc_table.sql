-- Automatic data-quality (QC) result per submitted questionnaire session.
-- Written by POST /api/submit for questionnaire v2; shown only to Test /
-- Tanuh Foundation logins in the clinician view ("Data QC" column).
USE `bcd_questionnaire`;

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
);
