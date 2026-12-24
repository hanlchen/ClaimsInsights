-- 3. How does denial rate differ by payer type, in-network versus out-of-network?
SELECT m.payer_type, c.network_status,
       count(*) FILTER (WHERE c.claim_status = 'Denied') AS denied,
       count(*) AS decided,
       count(DISTINCT c.member_id) AS members,
       round(100.0 * denied / decided, 2) AS denial_rate
FROM mart.fact_medical_claim c
JOIN mart.dim_member m USING (member_id)
WHERE c.claim_status IN ('Paid', 'Denied', 'Adjusted')
GROUP BY m.payer_type, c.network_status
ORDER BY m.payer_type, c.network_status;
