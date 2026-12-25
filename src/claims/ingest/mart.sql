-- The only layer agents may query. Columns are listed one by one so nothing is exposed by accident.
-- Left out on purpose: zip_code, plan_id, billing/prescriber/pharmacy NPI, nucc_taxonomy, auth_number,
-- ccw_* flags, fraud_pattern_type, hedis_* and all adherence data.

CREATE VIEW mart.dim_member AS
SELECT member_id, age, age_band, sex, race_ethnicity, state, payer_type, plan_type, income_band,
       dual_eligible_flag, lis_flag, hcc_risk_score, n_chronic_conditions, care_management_flag,
       enrollment_start, enrollment_end
FROM clean.members;

CREATE VIEW mart.dim_provider AS
SELECT provider_npi, provider_type, specialty, state, network_status
FROM clean.providers;

CREATE VIEW mart.dim_denial_code AS
SELECT denial_code, denial_reason FROM clean.denial_codes;

CREATE VIEW mart.fact_medical_claim AS
SELECT c.claim_id, c.member_id, c.claim_type, c.claim_status,
       service_date_from, service_date_to, adjudication_date,
       year(service_date_from)::INTEGER AS service_year,
       date_trunc('month', service_date_from)::DATE AS service_month,
       c.rendering_npi, c.provider_specialty, p.state AS provider_state, c.network_status,
       primary_icd10_cm, dx2, cpt_code, cpt_category, drg_code, mdc_code, revenue_code,
       place_of_service, pos_description, service_units, length_of_stay,
       billed_amount, allowed_amount, paid_amount,
       member_deductible, member_copay, member_coinsurance, member_oop, cob_amount,
       denial_code_carc AS denial_code,
       auth_required_flag, er_flag, preventive_flag, elective_flag, high_cost_flag, readmission_flag_30d,
       fraud_label,
       dq_member_cost_above_allowed, dq_paid_plus_member_not_allowed, dq_adjudicated_before_service_end
FROM clean.medical_claims c
LEFT JOIN clean.providers p ON p.provider_npi = c.rendering_npi;  -- one row per provider, so no claim is repeated

CREATE VIEW mart.fact_pharmacy_claim AS
SELECT rx_claim_id, member_id, fill_date, paid_date, end_date AS supply_end_date,
       year(fill_date)::INTEGER AS fill_year,
       date_trunc('month', fill_date)::DATE AS fill_month,
       ndc_11, drug_name_generic, drug_name_brand, therapeutic_class, atc_code, formulary_tier,
       days_supply, quantity_dispensed, refill_number, pharmacy_type,
       specialty_rx_flag, compounded_flag, early_refill_flag,
       ingredient_cost, dispensing_fee, gross_amount_due, copay_amount, plan_paid, dir_fee_amount,
       fraud_label_rx,
       dq_copay_above_gross
FROM clean.pharmacy_claims;

-- One row per member for each month of 2021 to 2023 in which they were enrolled on the first day.
CREATE VIEW mart.member_month AS
SELECT m.member_id, c.month_start::DATE AS month_start, year(c.month_start)::INTEGER AS year
FROM clean.members m
JOIN generate_series(DATE '2021-01-01', DATE '2023-12-01', INTERVAL 1 MONTH) AS c(month_start)
  ON c.month_start BETWEEN m.enrollment_start AND m.enrollment_end;
