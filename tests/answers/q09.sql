-- 9. Why did medical cost change between 2022 and 2023?
-- Splits the change in medical paid into three parts that add up exactly:
--   volume        more or fewer claims, at the 2022 average cost per claim
--   mix           claims moving between groups, at each group's 2022 average cost
--   average cost  each group's average cost changing, at the 2023 number of claims
-- Pended claims are left out. Denied claims count as claims that cost $0.
WITH claims AS (
    SELECT c.service_year, c.paid_amount, c.claim_type, m.payer_type, c.provider_specialty
    FROM mart.fact_medical_claim c JOIN mart.dim_member m USING (member_id)
    WHERE c.claim_status <> 'Pended' AND c.service_year IN (2022, 2023)
),
long AS (   -- the same claims, grouped three different ways
    SELECT 'claim_type' AS split_by, claim_type AS grp, service_year, paid_amount FROM claims
    UNION ALL SELECT 'payer_type', payer_type, service_year, paid_amount FROM claims
    UNION ALL SELECT 'provider_specialty', provider_specialty, service_year, paid_amount FROM claims
),
grouped AS (
    SELECT split_by, grp,
           count(*) FILTER (WHERE service_year = 2022)::DOUBLE AS n0,
           count(*) FILTER (WHERE service_year = 2023)::DOUBLE AS n1,
           sum(paid_amount) FILTER (WHERE service_year = 2022)::DOUBLE AS paid0,
           sum(paid_amount) FILTER (WHERE service_year = 2023)::DOUBLE AS paid1
    FROM long GROUP BY 1, 2
),
totals AS (
    SELECT split_by, sum(n0) AS t0, sum(n1) AS t1, sum(paid0) AS p0, sum(paid1) AS p1
    FROM grouped GROUP BY 1
)
SELECT split_by,
       any_value(t0)::INTEGER AS claims_2022, any_value(t1)::INTEGER AS claims_2023,
       round(any_value(p0), 2) AS paid_2022, round(any_value(p1), 2) AS paid_2023,
       round(any_value(p1 - p0), 2) AS change,
       round(any_value((t1 - t0) * p0 / t0), 2) AS volume,
       round(sum((n1 - t1 * n0 / t0) * paid0 / n0), 2) AS mix,
       round(sum(n1 * (paid1 / n1 - paid0 / n0)), 2) AS average_cost
FROM grouped JOIN totals USING (split_by)
GROUP BY split_by
ORDER BY split_by;
