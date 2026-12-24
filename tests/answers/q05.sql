-- 5. What was medical cost per member per month for each year?
WITH cost AS (
    SELECT service_year AS year, sum(paid_amount) AS medical_paid
    FROM mart.fact_medical_claim
    WHERE claim_status <> 'Pended'
    GROUP BY 1
),
months AS (
    SELECT year, count(*) AS member_months FROM mart.member_month GROUP BY 1
)
SELECT year, medical_paid, member_months, round(medical_paid / member_months, 2) AS medical_pmpm
FROM cost JOIN months USING (year)
ORDER BY year;
