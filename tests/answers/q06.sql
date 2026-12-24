-- 6. Which payer type has the most ER visits per 1,000 members?
WITH visits AS (
    SELECT m.payer_type, count(DISTINCT (c.member_id, c.service_date_from)) AS er_visits
    FROM mart.fact_medical_claim c JOIN mart.dim_member m USING (member_id)
    WHERE c.er_flag = 1
    GROUP BY 1
),
months AS (
    SELECT m.payer_type, count(*) AS member_months, count(DISTINCT m.member_id) AS members
    FROM mart.member_month JOIN mart.dim_member m USING (member_id)
    GROUP BY 1
)
SELECT payer_type, members, er_visits, member_months,
       round(12000.0 * er_visits / member_months, 2) AS er_visits_per_1000
FROM months LEFT JOIN visits USING (payer_type)
ORDER BY er_visits_per_1000 DESC;
