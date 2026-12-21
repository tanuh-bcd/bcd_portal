-- One row per session for which a low-Data-QC alert was sent, failed, or deliberately skipped.
-- The session_id primary key is what prevents duplicate alert emails.
USE `bcd_questionnaire`;

CREATE TABLE IF NOT EXISTS session_qc_alert_log (
    session_id VARCHAR(36) NOT NULL PRIMARY KEY,
    status VARCHAR(10) NOT NULL,            -- sent | failed | skipped
    recipient_email VARCHAR(255) NULL,
    qc_score INT NOT NULL,
    detail VARCHAR(1000) NULL,              -- skip reason / failure detail
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_session_qc_alert_status (status)
);
