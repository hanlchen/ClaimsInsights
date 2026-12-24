-- 12. Which provider has the highest claims, and how does it compare with the second highest?
-- All three years. Ranked by dollars paid on medical claims, with pended left out. Each is compared with its own specialty.
WITH providers AS (
    SELECT c.rendering_npi AS npi, any_value(p.specialty) AS specialty, any_value(p.state) AS state,
           sum(c.paid_amount) AS paid, count(*) AS claims
    FROM mart.fact_medical_claim c JOIN mart.dim_provider p ON p.provider_npi = c.rendering_npi
    WHERE c.claim_status <> 'Pended'
    GROUP BY 1
)
SELECT npi, specialty, state, paid, claims, round(paid / claims, 2) AS cost_per_claim,
       round(sum(paid) OVER s / sum(claims) OVER s, 2) AS specialty_cost_per_claim,
       rank() OVER (PARTITION BY specialty ORDER BY paid DESC) AS specialty_rank,
       count(*) OVER s AS specialty_providers,
       rank() OVER (ORDER BY paid DESC) AS paid_rank, rank() OVER (ORDER BY claims DESC) AS claims_rank
FROM providers
WINDOW s AS (PARTITION BY specialty)
ORDER BY paid DESC;
