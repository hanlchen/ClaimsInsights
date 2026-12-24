-- Trap handling and quality flags. Reads typed.* (same rows and columns as raw, correct types).
-- A flag of 1 marks a row to report. No row is removed.

CREATE TABLE clean.members AS
SELECT * REPLACE (CASE WHEN age_band IS NULL AND age = 0 THEN '0-17' ELSE age_band END AS age_band)
FROM typed.members;

CREATE TABLE clean.providers AS SELECT * FROM typed.providers;

CREATE TABLE clean.medical_claims AS
SELECT
    c.* EXCLUDE (dx3, dx4, dx5, modifier1, modifier2)  -- empty on every row; still in raw
        REPLACE (nullif(c.fraud_pattern_type, 'None') AS fraud_pattern_type),
    (c.service_date_from NOT BETWEEN m.enrollment_start AND m.enrollment_end)::INTEGER AS dq_outside_enrollment,
    (c.service_date_to < c.service_date_from)::INTEGER AS dq_service_end_before_start,
    (c.adjudication_date < c.service_date_from)::INTEGER AS dq_adjudicated_before_service,
    (c.adjudication_date < c.service_date_to)::INTEGER AS dq_adjudicated_before_service_end,
    (c.paid_amount > c.allowed_amount)::INTEGER AS dq_paid_above_allowed,
    (c.allowed_amount > c.billed_amount)::INTEGER AS dq_allowed_above_billed,
    (c.member_oop > c.allowed_amount)::INTEGER AS dq_member_cost_above_allowed,
    (abs(c.paid_amount + c.member_oop - c.allowed_amount) > 0.02)::INTEGER AS dq_paid_plus_member_not_allowed,
    (c.claim_status = 'Denied' AND c.paid_amount > 0)::INTEGER AS dq_denied_with_payment,
    (c.claim_status = 'Denied' AND c.member_oop > 0)::INTEGER AS dq_denied_with_member_cost,
    (c.claim_status = 'Pended' AND c.paid_amount > 0)::INTEGER AS dq_pended_with_payment,
    (p.provider_npi IS NULL)::INTEGER AS dq_unknown_provider,
    (c.network_status IS DISTINCT FROM p.network_status)::INTEGER AS dq_network_differs_from_provider,
    (c.provider_specialty IS DISTINCT FROM p.specialty)::INTEGER AS dq_specialty_differs_from_provider
FROM typed.medical_claims c
JOIN typed.members m USING (member_id)
LEFT JOIN typed.providers p ON p.provider_npi = c.rendering_npi;

CREATE TABLE clean.pharmacy_claims AS
SELECT
    c.*,
    (c.fill_date NOT BETWEEN m.enrollment_start AND m.enrollment_end)::INTEGER AS dq_outside_enrollment,
    (c.paid_date < c.fill_date)::INTEGER AS dq_paid_before_fill,
    (c.copay_amount > c.gross_amount_due)::INTEGER AS dq_copay_above_gross,
    (abs(c.plan_paid - greatest(c.gross_amount_due - c.copay_amount - c.dir_fee_amount, 0)) > 0.02)::INTEGER
        AS dq_plan_paid_not_net_of_dir
FROM typed.pharmacy_claims c
JOIN typed.members m USING (member_id);

CREATE TABLE clean.adherence AS SELECT * FROM typed.adherence;
