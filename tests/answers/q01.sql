-- 1. What was our denial rate in 2023, and how does it compare with 2022?
SELECT service_year,
       count(*) FILTER (WHERE claim_status = 'Denied') AS denied,
       count(*) AS decided,
       round(100.0 * denied / decided, 2) AS denial_rate
FROM mart.fact_medical_claim
WHERE claim_status IN ('Paid', 'Denied', 'Adjusted') AND service_year IN (2022, 2023)
GROUP BY service_year
ORDER BY service_year;
