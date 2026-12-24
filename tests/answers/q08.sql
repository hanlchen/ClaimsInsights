-- 8. How much of total cost comes from the most expensive 10% of members?
WITH medical AS (
    SELECT member_id, sum(paid_amount) AS paid
    FROM mart.fact_medical_claim WHERE claim_status <> 'Pended' GROUP BY 1
),
pharmacy AS (
    SELECT member_id, sum(plan_paid) AS paid FROM mart.fact_pharmacy_claim GROUP BY 1
),
member_cost AS (
    SELECT m.member_id, coalesce(medical.paid, 0) + coalesce(pharmacy.paid, 0) AS total_cost
    FROM mart.dim_member m
    LEFT JOIN medical USING (member_id)
    LEFT JOIN pharmacy USING (member_id)
),
ranked AS (
    SELECT *, row_number() OVER (ORDER BY total_cost DESC, member_id) AS position, count(*) OVER () AS members
    FROM member_cost
)
SELECT count(*) FILTER (WHERE position <= 0.10 * members) AS top_members,
       min(total_cost) FILTER (WHERE position <= 0.10 * members) AS lowest_cost_in_top,
       sum(total_cost) FILTER (WHERE position <= 0.10 * members) AS top_cost,
       sum(total_cost) AS cost_all,
       round(100.0 * top_cost / cost_all, 2) AS share_of_cost
FROM ranked;
