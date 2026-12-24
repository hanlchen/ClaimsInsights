-- 11. What year had the highest claim cost, and what caused it?
-- Cost is medical paid (pended left out) plus pharmacy paid. The highest year is compared with the next highest.
-- The gap is split as in question 9: medical by claim type, pharmacy by drug class.
WITH claims AS (
    SELECT 'medical' AS part, service_year AS y, claim_type AS grp, paid_amount AS paid
    FROM mart.fact_medical_claim WHERE claim_status <> 'Pended'
    UNION ALL
    SELECT 'pharmacy', fill_year, therapeutic_class, plan_paid FROM mart.fact_pharmacy_claim
),
years AS (SELECT y, sum(paid) AS cost, row_number() OVER (ORDER BY sum(paid) DESC) AS place FROM claims GROUP BY y),
grouped AS (
    SELECT part, grp,
           count(*) FILTER (WHERE place = 2)::DOUBLE AS n0, count(*) FILTER (WHERE place = 1)::DOUBLE AS n1,
           sum(paid) FILTER (WHERE place = 2)::DOUBLE AS paid0, sum(paid) FILTER (WHERE place = 1)::DOUBLE AS paid1
    FROM claims JOIN years USING (y) WHERE place <= 2 GROUP BY 1, 2
),
totals AS (SELECT part, sum(n0) AS t0, sum(n1) AS t1, sum(paid0) AS p0, sum(paid1) AS p1 FROM grouped GROUP BY 1)
SELECT part,
       (SELECT y FROM years WHERE place = 1) AS highest_year, (SELECT y FROM years WHERE place = 2) AS next_year,
       (SELECT cost FROM years WHERE place = 1) AS highest_cost, (SELECT cost FROM years WHERE place = 2) AS next_cost,
       round(any_value(p1 - p0), 2) AS change,
       round(any_value((t1 - t0) * p0 / t0), 2) AS volume,
       round(sum((n1 - t1 * n0 / t0) * paid0 / n0), 2) AS mix,
       round(sum(paid1 - n1 * paid0 / n0), 2) AS average_cost
FROM grouped JOIN totals USING (part)
GROUP BY part
ORDER BY part;
