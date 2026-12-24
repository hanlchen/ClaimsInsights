-- 2. What are the top 5 denial reasons by count, and how many billed dollars does each represent?
SELECT c.denial_code, d.denial_reason, count(*) AS denied, sum(c.billed_amount) AS billed
FROM mart.fact_medical_claim c
JOIN mart.dim_denial_code d USING (denial_code)   -- one row per code, so no claims are repeated
WHERE c.claim_status = 'Denied'
GROUP BY c.denial_code, d.denial_reason
ORDER BY denied DESC
LIMIT 5;
