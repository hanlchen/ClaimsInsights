-- 7. What share of total cost comes from members with 3 or more chronic conditions?
WITH medical AS (
    SELECT member_id, sum(paid_amount) AS paid
    FROM mart.fact_medical_claim WHERE claim_status <> 'Pended' GROUP BY 1
),
pharmacy AS (
    SELECT member_id, sum(plan_paid) AS paid FROM mart.fact_pharmacy_claim GROUP BY 1
),
member_cost AS (   -- one row per member, so nothing is counted twice
    SELECT m.member_id, m.n_chronic_conditions,
           coalesce(medical.paid, 0) + coalesce(pharmacy.paid, 0) AS total_cost
    FROM mart.dim_member m
    LEFT JOIN medical USING (member_id)
    LEFT JOIN pharmacy USING (member_id)
)
SELECT count(*) FILTER (WHERE n_chronic_conditions >= 3) AS members_3_plus,
       round(100.0 * members_3_plus / count(*), 2) AS share_of_members,
       sum(total_cost) FILTER (WHERE n_chronic_conditions >= 3) AS cost_3_plus,
       sum(total_cost) AS cost_all,
       round(100.0 * cost_3_plus / cost_all, 2) AS share_of_cost
FROM member_cost;
