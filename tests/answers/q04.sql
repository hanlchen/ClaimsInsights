-- 4. Which provider specialties have the highest denial rates?
SELECT provider_specialty,
       count(*) FILTER (WHERE claim_status = 'Denied') AS denied,
       count(*) AS decided,
       count(DISTINCT member_id) AS members,
       round(100.0 * denied / decided, 2) AS denial_rate
FROM mart.fact_medical_claim
WHERE claim_status IN ('Paid', 'Denied', 'Adjusted')
GROUP BY provider_specialty
ORDER BY 100.0 * denied / decided DESC, provider_specialty;
