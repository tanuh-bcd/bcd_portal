-- Email template for the low-Data-QC alert sent to the hospital contact.
-- Runs against the application database (where email_templates lives).
USE `bcd_application2`;

INSERT INTO email_templates (template_key, subject, body_html, description)
VALUES (
    'data_qc_low_score_alert',
    'PinkShield AI | Data quality alert - Subject {{subject_id}} - QC {{qc_score}}% - {{hospital_name}}',
    '<!doctype html><html><body style="margin:0;background:#f4f7f9;font-family:Arial,sans-serif;color:#263238"><table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center" style="padding:24px"><table role="presentation" width="640" cellspacing="0" cellpadding="0" style="max-width:640px;background:#ffffff;border-radius:8px;border:1px solid #dde5e8"><tr><td style="background:#14868C;color:#ffffff;padding:18px 24px;font-size:18px;font-weight:bold">PinkShield AI | Data quality alert</td></tr><tr><td style="padding:24px;font-size:14px;line-height:1.5">{{test_banner}}<p>Dear {{contact_person_html}},</p><p>A questionnaire submitted from <b>{{hospital_name_html}}</b> has a low <b>Data QC score of {{qc_score}}%</b> (alert threshold: below {{threshold}}%). The record was saved, but several data-quality checks did not pass, so it may need your review.</p><table role="presentation" cellspacing="0" cellpadding="6" style="border-collapse:collapse;margin:12px 0;font-size:14px"><tr><td style="background:#eef6f7;border:1px solid #dde5e8"><b>Subject ID</b></td><td style="border:1px solid #dde5e8">{{subject_id_html}}</td></tr><tr><td style="background:#eef6f7;border:1px solid #dde5e8"><b>Hospital</b></td><td style="border:1px solid #dde5e8">{{hospital_name_html}}</td></tr><tr><td style="background:#eef6f7;border:1px solid #dde5e8"><b>Submitted</b></td><td style="border:1px solid #dde5e8">{{submitted_at}}</td></tr><tr><td style="background:#eef6f7;border:1px solid #dde5e8"><b>Data QC score</b></td><td style="border:1px solid #dde5e8">{{qc_score}}% ({{passed_checks}} of {{total_checks}} checks passed, {{failed_count}} failed)</td></tr></table><p><b>Why the score is low</b></p>{{failed_checks_html}}<p><b>What you can do</b></p><ul style="padding-left:18px;margin:8px 0"><li>Open the subject in the portal and review the responses listed above: <a href="{{login_url}}">{{login_url}}</a></li><li>If an answer was entered incorrectly, please re-check it with the participant and let us know.</li><li>For questions about this alert, write to <a href="mailto:{{support_email}}">{{support_email}}</a>.</li></ul><p style="color:#78909c;font-size:12px;margin-top:20px">This is an automated message from the PinkShield AI portal. The participant\'s submission and risk result are not affected by this alert.</p></td></tr></table></td></tr></table></body></html>',
    'Alert to the hospital contact when a submission Data QC score is below the threshold'
)
AS new
ON DUPLICATE KEY UPDATE
    subject = new.subject,
    body_html = new.body_html,
    description = new.description;
